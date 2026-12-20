"""src/lib/inkorg/__tests__/pairs.test.ts (documents.api.07): the invoice and receipt pairing, pure."""

from typing import Any

from api.documents.inkorg_pairs import (
  delivery_keys,
  may_pair,
  normalise_invoice_number,
  normalise_supplier_name,
  pair_inbox_items,
  pair_with_booked_halves,
  purchase_agreement,
  purchase_facts,
)
from api.tests.documents.inkorg_fixtures import make_item, reading

# The X subscription mail (a real case): one forwarded mail, two PDFs.
MAIL = "resend-mail-x"


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    **make_item(
      id="invoice",
      source="email",
      document_id="doc-invoice",
      extracted_data=reading(
        documentKind="supplier_invoice",
        supplier={"name": "X Corp."},
        invoice={"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "dueDate": "2026-10-03", "currency": "SEK"},
        totals={"total": 83},
      ),
    ),
    "resend_email_id": MAIL,
    **overrides,
  }


def receipt(**overrides: Any) -> dict[str, Any]:
  return {
    **make_item(
      id="receipt",
      source="email",
      document_id="doc-receipt",
      extracted_data=reading(
        documentKind="receipt",
        supplier={"name": "X Corp."},
        invoice={"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
        totals={"total": 83},
        payment={"method": "card", "cardLast4": "3667"},
      ),
    ),
    "resend_email_id": MAIL,
    **overrides,
  }


def with_reading(item: dict[str, Any], **overrides: Any) -> dict[str, Any]:
  return {**item, "extracted_data": reading(**overrides)}


class TestPurchaseFacts:
  def test_reads_an_invoice_and_a_receipt_normalised(self) -> None:
    assert purchase_facts(invoice()) == {
      "kind": "supplier_invoice",
      "invoiceNumber": "J0LVRPBD-0003",
      "supplier": "x corp",
      "total": 83,
      "currency": "SEK",
      "date": "2026-10-03",
    }
    assert (purchase_facts(receipt()) or {}).get("kind") == "receipt"

  def test_reads_nothing_for_another_kind_a_credit_or_a_document_without_a_total(self) -> None:
    assert purchase_facts(with_reading(invoice(), documentKind="government_letter", totals={"total": 83})) is None
    assert purchase_facts(with_reading(invoice(), documentKind="credit_note", totals={"total": -83})) is None
    assert purchase_facts(with_reading(invoice(), documentKind="supplier_invoice")) is None
    assert purchase_facts({"extracted_data": None}) is None

  def test_normalises_invoice_numbers_and_supplier_names_never_inventing_one(self) -> None:
    assert normalise_invoice_number(" #j0lvrpbd - 0003 ") == "J0LVRPBD-0003"
    assert normalise_invoice_number("  ") is None
    assert normalise_supplier_name("X Corp.") == "x corp"
    assert normalise_supplier_name("Åhléns AB") == "åhléns ab"
    assert normalise_supplier_name("...") is None


class TestPurchaseAgreement:
  inv = purchase_facts(invoice())
  rec = purchase_facts(receipt())
  assert inv is not None and rec is not None

  def test_agrees_on_the_invoice_number_when_both_carry_one(self) -> None:
    assert purchase_agreement(self.inv, self.rec) == "invoice_number"

  def test_two_different_invoice_numbers_are_two_purchases_whatever_else_agrees(self) -> None:
    assert purchase_agreement(self.inv, {**self.rec, "invoiceNumber": "J0LVRPBD-0004"}) is None

  def test_without_a_number_on_one_side_the_same_supplier_amount_and_date(self) -> None:
    assert purchase_agreement(self.inv, {**self.rec, "invoiceNumber": None}) == "supplier_amount_date"
    assert purchase_agreement(self.inv, {**self.rec, "invoiceNumber": None, "date": "2026-10-04"}) is None
    assert purchase_agreement(self.inv, {**self.rec, "invoiceNumber": None, "supplier": "y corp"}) is None
    assert purchase_agreement(self.inv, {**self.rec, "invoiceNumber": None, "date": None}) is None

  def test_never_agrees_on_a_different_amount_or_currency_the_number_included(self) -> None:
    assert purchase_agreement(self.inv, {**self.rec, "total": 83.01}) is None
    assert purchase_agreement(self.inv, {**self.rec, "total": 83.004}) == "invoice_number"
    assert purchase_agreement(self.inv, {**self.rec, "currency": "USD"}) is None

  def test_pairs_an_invoice_with_a_receipt_only_in_that_order(self) -> None:
    assert purchase_agreement(self.rec, self.inv) is None
    assert purchase_agreement(self.inv, self.inv) is None


class TestDeliveryKeys:
  def test_names_the_arrivals_the_inbound_mail_and_the_hunted_message(self) -> None:
    assert delivery_keys(invoice(), ["arr-1"]) == ["arrival:arr-1", f"email:{MAIL}"]
    assert delivery_keys({**invoice(), "resend_email_id": None, "source": "mail_hunt", "channel_context": {"mail_message_id": "gm-1"}}) == ["message:gm-1"]
    assert delivery_keys({**invoice(), "resend_email_id": None}) == []


NO_NUMBER_RECEIPT = {
  "documentKind": "receipt",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
}


class TestPairInboxItems:
  def test_pairs_the_invoice_and_the_receipt_of_one_mail_on_the_invoice_number(self) -> None:
    pairs = pair_inbox_items([invoice(), receipt()])
    assert pairs.get("invoice") == {"role": "invoice", "receipt_item_id": "receipt", "basis": "invoice_number"}
    assert pairs.get("receipt") == {"role": "receipt", "invoice_item_id": "invoice", "basis": "invoice_number"}

  def test_pairs_on_the_supplier_amount_and_date_when_the_receipt_carries_no_number(self) -> None:
    pairs = pair_inbox_items(
      [
        invoice(),
        with_reading(
          receipt(), documentKind="receipt", supplier={"name": "X CORP"}, invoice={"invoiceDate": "2026-10-03", "currency": "SEK"}, totals={"total": 83}
        ),
      ]
    )
    assert pairs["invoice"]["basis"] == "supplier_amount_date"

  def test_pairs_through_an_arrival_when_the_items_carry_no_mail_id_a_newer_door(self) -> None:
    pairs = pair_inbox_items(
      [{**invoice(), "resend_email_id": None}, {**receipt(), "resend_email_id": None}],
      {"arrival_ids": {"invoice": ["arr-1"], "receipt": ["arr-1", "arr-2"]}},
    )
    assert pairs["receipt"] == {**pairs["receipt"], "role": "receipt", "invoice_item_id": "invoice"}

  def test_does_not_pair_different_amounts(self) -> None:
    other = with_reading(
      receipt(), documentKind="receipt", invoice={"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"}, totals={"total": 166}
    )
    assert len(pair_inbox_items([invoice(), other])) == 0

  def test_does_not_pair_a_receipt_from_another_mail(self) -> None:
    assert len(pair_inbox_items([invoice(), receipt(resend_email_id="another-mail")])) == 0
    # No delivery key at all: never one arrival.
    assert len(pair_inbox_items([{**invoice(), "resend_email_id": None}, {**receipt(), "resend_email_id": None}])) == 0

  def test_does_not_pair_two_invoices_with_one_receipt_that_fits_both(self) -> None:
    second = {**invoice(), "id": "invoice-2", "document_id": "doc-invoice-2"}
    no_number = with_reading(receipt(), **NO_NUMBER_RECEIPT)
    plain = with_reading(
      invoice(), documentKind="supplier_invoice", supplier={"name": "X Corp."}, invoice={"invoiceDate": "2026-10-03", "currency": "SEK"}, totals={"total": 83}
    )
    assert len(pair_inbox_items([plain, {**plain, "id": "invoice-2"}, no_number])) == 0
    # Two invoices with the same number and amount: no telling which one the receipt pays.
    assert len(pair_inbox_items([invoice(), second, receipt()])) == 0

  def test_pairs_the_one_invoice_the_receipt_names_when_the_mail_carries_two(self) -> None:
    other = with_reading(
      {**invoice(), "id": "invoice-2"},
      documentKind="supplier_invoice",
      supplier={"name": "X Corp."},
      invoice={"invoiceNumber": "J0LVRPBD-0004", "invoiceDate": "2026-10-03", "currency": "SEK"},
      totals={"total": 83},
    )
    pairs = pair_inbox_items([invoice(), other, receipt()])
    assert pairs["receipt"]["invoice_item_id"] == "invoice"
    assert "invoice-2" not in pairs

  def test_does_not_pair_one_invoice_with_two_receipts(self) -> None:
    second = {**receipt(), "id": "receipt-2"}
    assert len(pair_inbox_items([invoice(), receipt(), second])) == 0

  def test_pairs_only_what_is_still_waiting_in_the_inbox(self) -> None:
    assert len(pair_inbox_items([invoice(created_supplier_invoice_id="si-1"), receipt()])) == 0
    assert len(pair_inbox_items([invoice(), receipt(created_journal_entry_id="je-1")])) == 0
    assert len(pair_inbox_items([invoice(), receipt(routed_to_arkiv_at="2026-10-04T00:00:00Z")])) == 0
    assert len(pair_inbox_items([invoice(), receipt(status="processing")])) == 0
    assert len(pair_inbox_items([invoice(), receipt(status="error")])) == 0
    # Booked through its matched bank row, its underlag on the verifikat.
    booked = invoice(matched_transaction_id="tx-1", matched_transaction_journal_entry_id="je-1", underlag_status="anchored")
    assert len(pair_inbox_items([booked, receipt()])) == 0

  def test_keeps_a_pair_while_one_is_matched_to_a_bank_row_not_when_they_name_two_rows(self) -> None:
    assert len(pair_inbox_items([invoice(matched_transaction_id="tx-1"), receipt()])) == 2
    assert len(pair_inbox_items([invoice(matched_transaction_id="tx-1"), receipt(matched_transaction_id="tx-1")])) == 2
    assert len(pair_inbox_items([invoice(matched_transaction_id="tx-1"), receipt(matched_transaction_id="tx-2")])) == 0

  def test_reads_an_invoice_whose_booking_just_landed_as_open_when_asked_to_its_receipt_follows_it(self) -> None:
    booked = invoice(created_supplier_invoice_id="si-1")
    assert pair_inbox_items([booked, receipt()], {"assume_open": {"invoice"}})["receipt"]["invoice_item_id"] == "invoice"

  def test_reads_which_is_which_off_each_document_not_off_the_mails_tag_that_says_the_same_of_both(self) -> None:
    assert len(pair_inbox_items([invoice(kind_hint="supplier_invoice"), receipt(kind_hint="supplier_invoice")])) == 2
    assert len(pair_inbox_items([invoice(kind_hint="receipt"), receipt(kind_hint="receipt")])) == 2
    # An unread kind falls back to the declared one.
    unlabelled = with_reading(
      receipt(kind_hint="receipt"),
      supplier={"name": "X Corp."},
      invoice={"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
      totals={"total": 83},
    )
    assert pair_inbox_items([invoice(), unlabelled])["receipt"]["role"] == "receipt"

  def test_reads_each_item_once_however_often_it_is_listed(self) -> None:
    assert len(pair_inbox_items([invoice(), invoice(), receipt()])) == 2

  def test_keeps_the_receipt_with_an_invoice_registered_and_still_unpaid(self) -> None:
    registered = invoice(created_supplier_invoice_id="si-1")
    pairs = pair_inbox_items([registered, receipt()], {"awaiting_payment": {"invoice"}})
    assert pairs.get("invoice") == {"role": "invoice", "receipt_item_id": "receipt", "basis": "invoice_number"}
    assert pairs.get("receipt") == {"role": "receipt", "invoice_item_id": "invoice", "basis": "invoice_number"}

  def test_lets_go_of_the_receipt_once_the_invoice_is_paid(self) -> None:
    # Paid: the caller no longer names it as awaiting payment.
    assert len(pair_inbox_items([invoice(created_supplier_invoice_id="si-1"), receipt()], {"awaiting_payment": set()})) == 0

  def test_an_unpaid_registration_counts_for_an_invoice_only_never_for_a_receipt_a_verifikat_or_arkiv(self) -> None:
    # A receipt registered as a supplier invoice is not a purchase waiting for its receipt.
    registered_receipt = receipt(created_supplier_invoice_id="si-2")
    assert len(pair_inbox_items([invoice(), registered_receipt], {"awaiting_payment": {"receipt"}})) == 0
    # Booked on a verifikat as well, or moved to Arkiv: not waiting for anything.
    booked = invoice(created_supplier_invoice_id="si-1", created_journal_entry_id="je-1")
    assert len(pair_inbox_items([booked, receipt()], {"awaiting_payment": {"invoice"}})) == 0
    archived = invoice(created_supplier_invoice_id="si-1", routed_to_arkiv_at="2026-10-04T00:00:00Z")
    assert len(pair_inbox_items([archived, receipt()], {"awaiting_payment": {"invoice"}})) == 0
    # The receipt still has to be open.
    pairs = pair_inbox_items([invoice(created_supplier_invoice_id="si-1"), receipt(created_journal_entry_id="je-pay")], {"awaiting_payment": {"invoice"}})
    assert len(pairs) == 0


class TestMayPair:
  def test_is_an_open_invoice_or_receipt_with_a_total(self) -> None:
    assert may_pair(invoice()) is True
    assert may_pair(receipt(created_journal_entry_id="je-1")) is False
    assert may_pair(with_reading(invoice(), documentKind="other", totals={"total": 83})) is False

  def test_is_also_an_invoice_registered_and_still_unpaid_when_the_caller_says_so(self) -> None:
    registered = invoice(created_supplier_invoice_id="si-1")
    assert may_pair(registered) is False
    assert may_pair(registered, {"invoice"}) is True


class TestPairWithBookedHalves:
  def test_the_invoice_open_its_receipt_booked_the_invoice_is_the_bookings_companion(self) -> None:
    pairs = pair_with_booked_halves([invoice(), receipt(created_journal_entry_id="je-1")])
    assert pairs.get("invoice") == {"role": "booked_companion", "booked_item_id": "receipt", "booked_kind": "receipt", "basis": "invoice_number"}
    assert "receipt" not in pairs

  def test_the_receipt_open_its_invoice_registered_and_paid_the_receipt_is_the_bookings_companion(self) -> None:
    paid = invoice(created_supplier_invoice_id="si-1")
    assert pair_with_booked_halves([paid, receipt()], {"paid_supplier_invoices": {"invoice"}}).get("receipt") == {
      "role": "booked_companion",
      "booked_item_id": "invoice",
      "booked_kind": "invoice",
      "basis": "invoice_number",
    }
    # Registered and not paid (nor named paid): not a booked half, the unpaid pair rule applies instead.
    assert len(pair_with_booked_halves([paid, receipt()])) == 0

  def test_a_half_booked_through_its_matched_bank_row_its_underlag_on_the_verifikat_is_booked_too(self) -> None:
    on_row = receipt(matched_transaction_id="tx-1", matched_transaction_journal_entry_id="je-1", underlag_status="anchored")
    assert pair_with_booked_halves([invoice(), on_row])["invoice"]["booked_item_id"] == "receipt"

  def test_never_pairs_different_amounts_another_mail_or_two_halves_both_open(self) -> None:
    other_amount = with_reading(
      receipt(created_journal_entry_id="je-1"),
      documentKind="receipt",
      supplier={"name": "X Corp."},
      invoice={"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
      totals={"total": 90},
    )
    assert len(pair_with_booked_halves([invoice(), other_amount])) == 0
    assert len(pair_with_booked_halves([invoice(), receipt(created_journal_entry_id="je-1", resend_email_id="other-mail")])) == 0
    assert len(pair_with_booked_halves([invoice(), receipt()])) == 0

  def test_one_to_one_an_open_half_that_fits_a_booked_half_and_another_document_pairs_with_neither(self) -> None:
    booked = receipt(created_journal_entry_id="je-1")
    second_open = {**receipt(), "id": "receipt-2"}
    assert len(pair_with_booked_halves([invoice(), booked, second_open])) == 0
    # Two open invoices that both fit one booked receipt: neither.
    second_invoice = {**invoice(), "id": "invoice-2"}
    assert len(pair_with_booked_halves([invoice(), second_invoice, booked])) == 0

  def test_leaves_an_open_half_already_in_a_pair_and_one_matched_to_a_bank_row_of_its_own_alone(self) -> None:
    assert len(pair_with_booked_halves([invoice(), receipt(created_journal_entry_id="je-1")], {"paired": {"invoice"}})) == 0
    assert len(pair_with_booked_halves([invoice(matched_transaction_id="tx-own"), receipt(created_journal_entry_id="je-1")])) == 0
    # An Arkiv document is neither half.
    archived = receipt(created_journal_entry_id="je-1", routed_to_arkiv_at="2026-10-04T00:00:00Z")
    assert len(pair_with_booked_halves([invoice(), archived])) == 0
