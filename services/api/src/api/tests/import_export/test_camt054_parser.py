"""The bank's camt.054 notification read (port of src/lib/import/camt054/__tests__/parser.test.ts, 22 cases)."""

import re
from typing import Any

from api.payment_files.luhn import format_bankgiro_number
from api.sie.camt054.parser import detect_camt054, parse_camt054
from api.tests.import_export.bgmax_file import OTHER_BG, OWN_BG, OWN_BG_DIGITS, PAYER_BG_DIGITS, september_file
from api.tests.import_export.camt054_file import OWN_BBAN, OWN_IBAN, Structured, december_file, document, entry, notification, payment

OTHER_BG_DIGITS = OTHER_BG.replace("-", "")
DAY = "2026-12-01"


def one(*entries: str, version: str = "02", **account: Any) -> dict[str, Any]:
  return parse_camt054(document(notification(*entries, **account), version=version))


def prefixed(xml: str) -> str:
  """The same document as a serializer with a declared namespace prefix writes it."""
  return re.sub(r"<(/?)(?=[A-Z])", r"<\1ns2:", xml.replace("xmlns=", "xmlns:ns2=", 1))


def pick(row: dict[str, Any], *keys: str) -> tuple[Any, ...]:
  return tuple(row[key] for key in keys)


def kinds(deposit: dict[str, Any]) -> list[tuple[Any, ...]]:
  return [pick(p, "kind", "amount") for p in deposit["payments"]]


def issues(result: dict[str, Any]) -> list[tuple[Any, ...]]:
  return [pick(issue, "entry", "severity") for issue in result["issues"]]


class TestDetectCamt054:
  def test_recognises_a_notification_by_its_content_whatever_it_is_called(self) -> None:
    for content in (december_file(), f"\ufeff  {december_file()}", prefixed(december_file())):
      assert detect_camt054(content)

  def test_leaves_a_statement_a_bg_max_file_and_a_csv_alone_even_one_that_mentions_camt054(self) -> None:
    statement = '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02">{}</Document>'
    mention = "<BkToCstmrStmt><Stmt><Ntry><AddtlNtryInf>Se camt.054, BkToCstmrDbtCdtNtfctn</AddtlNtryInf></Ntry></Stmt></BkToCstmrStmt>"
    csv = "Datum;Text;Belopp\n2026-12-01;camt.054 avisering;1500,00"
    for content in (statement.format("<BkToCstmrStmt/>"), statement.format(mention), september_file(), csv):
      assert not detect_camt054(content)


class TestParseCamt054:
  def test_reads_a_booked_credit_entry_as_a_deposit_with_one_payment_per_txdtls(self) -> None:
    result = parse_camt054(december_file())
    assert pick(result, "rejected_deposits", "skipped_entries", "date_from", "date_to", "issues") == (0, 0, DAY, DAY, [])
    [deposit] = result["deposits"]
    payments = deposit.pop("payments")
    assert deposit == {
      "bankgiro": OWN_BG,
      "bank_account": OWN_IBAN,
      "account": {"iban": OWN_IBAN, "clearing": None, "account_number": None},
      "date": DAY,
      "value_date": DAY,
      "booked": True,
      "serial": None,
      "amount": 1500,
      "currency": "SEK",
    }
    blank = {"kind": "payment", "payer_bankgiro": None, "extra_references": [], "message": None, "payer_org_number": None}
    assert payments == [
      {
        **blank,
        "amount": 500,
        "payer_bankgiro": format_bankgiro_number(PAYER_BG_DIGITS),
        "reference": "10017",
        "reference_code": "2",
        "payer_name": "Kund AB",
        "bgc_serial": "492950108394",
      },
      {
        **blank,
        "amount": 750,
        "reference": "1004",
        "reference_code": "3",
        "message": "Faktura 1004",
        "payer_name": "Fjärde Kunden AB",
        "bgc_serial": "492950108395",
      },
      {
        **blank,
        "amount": 250,
        "reference": None,
        "reference_code": "0",
        "payer_name": "Bolaget i Norr AB",
        "payer_org_number": "5591234567",
        "bgc_serial": "492950108396",
      },
    ]

  def test_reads_prefixed_element_names_and_ignores_commented_out_elements(self) -> None:
    assert len(parse_camt054(prefixed(december_file()))["deposits"][0]["payments"]) == 3
    hidden = '<NtryDtls><!-- <TxDtls><AmtDtls><TxAmt><Amt Ccy="SEK">1.00</Amt></TxAmt></AmtDtls></TxDtls> -->'
    commented = parse_camt054(december_file().replace("<NtryDtls>", hidden))
    assert (commented["rejected_deposits"], len(commented["deposits"][0]["payments"])) == (0, 3)

  def test_reads_a_message_in_cdata_whole_a_comment_opener_inside_it_included(self) -> None:
    # A real comment follows the payment: the opener inside the CDATA must not swallow what lies between.
    cdata = payment("50.00", Structured(ocr="10017"), payer_name="Kund AB", unstructured=["<![CDATA[Faktura <1004> & <!-- mer]]>"])
    [read] = one(entry("50.00", DAY, f"{cdata}<!-- slut -->"))["deposits"][0]["payments"]
    assert pick(read, "message", "reference", "payer_name") == ("Faktura <1004> & <!-- mer", "10017", "Kund AB")

  def test_reads_every_form_of_an_xs_decimal_amount_and_no_negative_one(self) -> None:
    result = one(
      entry("+100.00", DAY, payment("99.5"), payment(".50")),
      entry("7.", "2026-12-02", payment("7")),
      entry("-5.00", "2026-12-03", payment("-5.00")),
    )
    assert [(float(d["amount"]), [float(p["amount"]) for p in d["payments"]]) for d in result["deposits"]] == [(100, [99.5, 0.5]), (7, [7])]
    assert result["rejected_deposits"] == 1

  def test_reads_the_newer_layout(self) -> None:
    """Status in <Cd>, a date-time, the payer in <Pty>, the amount under <TxDtls>."""
    paid = payment(
      None,
      Structured(number="F-2031"),
      own_amount="99.50",
      indicator="CRDT",
      servicer_ref="2026-12-01-09.10.37.990513",
      payer_name="Kund AB",
      party=True,
      payer_org="165560160680",
    )
    [deposit] = one(entry("99.50", "2026-12-01T23:30:00+00:00", paid, wrapped=True), version="08")["deposits"]
    # 23:30 UTC is the next day in Stockholm.
    assert (deposit["date"], float(deposit["amount"])) == ("2026-12-02", 99.5)
    [read] = deposit["payments"]
    assert float(read["amount"]) == 99.5
    details = pick(read, "payer_name", "payer_org_number", "reference", "reference_code", "bgc_serial")
    assert details == ("Kund AB", "5560160680", "F-2031", "3", "2026-12-01-09.10.37.990513")

  def test_takes_a_single_payment_without_an_amount_of_its_own_as_the_whole_entry(self) -> None:
    assert kinds(one(entry("321.00", DAY, payment(None, payer_name="Kund AB")))["deposits"][0]) == [("payment", 321)]

  def test_keeps_every_reference_the_ocr_first_then_invoice_numbers_then_what_a_credit_note_names(self) -> None:
    paid = payment(
      "800.00",
      Structured(number="1002", code="CINV", remitted="1000.00"),
      Structured(ocr="10017"),
      Structured(number="K-7", code="CREN", credit_note="200.00"),
      unstructured=["Två fakturor", "minus kredit"],
      additional=["Tack"],
    )
    [read] = one(entry("800.00", DAY, paid))["deposits"][0]["payments"]
    assert pick(read, "kind", "amount", "reference", "reference_code", "extra_references", "message") == (
      *("payment", 800, "10017", "2", ["1002", "K-7"]),
      "Två fakturor minus kredit Tack",
    )

  def test_subtracts_a_credit_note_the_bank_reports_as_a_payment_of_its_own_when_that_is_what_adds_up(self) -> None:
    payments = [
      payment("500.00", Structured(ocr="10017"), payment_info_id="A1"),
      payment("200.00", Structured(number="K-7", code="CREN", ocr="10025"), payment_info_id="A2"),
    ]
    result = one(entry("300.00", DAY, *payments, batch_id="00012", batch_count=2))
    assert result["issues"] == []
    [deposit] = result["deposits"]
    assert pick(deposit, "serial", "amount") == ("00012", 300)
    assert kinds(deposit) == [("payment", 500), ("deduction", -200)]
    assert [p["bgc_serial"] for p in deposit["payments"]] == ["A1", "A2"]
    assert pick(deposit["payments"][1], "reference", "extra_references") == ("10025", ["K-7"])

  def test_subtracts_a_payment_marked_as_a_debit_inside_the_entry(self) -> None:
    result = one(entry("400.00", DAY, payment("500.00"), payment("100.00", indicator="DBIT")))
    assert kinds(result["deposits"][0]) == [("payment", 500), ("deduction", -100)]

  def test_leaves_out_an_entry_whose_payments_do_not_add_up_to_it(self) -> None:
    result = one(entry("1000.00", DAY, payment("500.00"), payment("400.00")), entry("250.00", "2026-12-02", payment("250.00")))
    assert result["rejected_deposits"] == 1
    assert [pick(d, "date", "amount") for d in result["deposits"]] == [("2026-12-02", 250)]
    assert issues(result) == [(1, "error")]

  def test_leaves_out_an_entry_in_another_currency_or_with_ore_it_cannot_hold(self) -> None:
    result = one(entry("100.00", DAY, payment("100.00", currency="EUR")), entry("100.005", DAY, payment("100.005")))
    assert pick(result, "deposits", "rejected_deposits") == ([], 2)
    # The currency attribute written with spaces around its equals sign is the same attribute.
    spaced = document(notification(entry("100.00", DAY, payment("100.00", currency="USD")))).replace('Ccy="USD"', 'Ccy = "USD"')
    assert pick(parse_camt054(spaced), "deposits", "rejected_deposits") == ([], 1)

  def test_reads_only_invoices_and_credit_notes_as_references_never_another_kind_of_document(self) -> None:
    order = payment("300.00", Structured(number="1002", code="PUOR"))
    mixed = payment("500.00", Structured(number="4471", code="PUOR"), Structured(number="1003", code="CINV"), Structured(number="1004"))
    first, second = one(entry("800.00", DAY, order, mixed))["deposits"][0]["payments"]
    assert pick(first, "reference", "reference_code", "extra_references") == (None, "0", [])
    assert pick(second, "reference", "extra_references") == ("1003", ["1004"])

  def test_skips_what_is_no_deposit(self) -> None:
    """A debit, a pending entry, a reversal, an entry without payment details."""
    result = one(
      entry("10.00", DAY, payment("10.00"), indicator="DBIT"),
      entry("20.00", DAY, payment("20.00"), status="PDNG"),
      entry("30.00", DAY, payment("30.00"), reversal="true"),
      entry("35.00", DAY, payment("35.00"), reversal="1"),
      entry("40.00", DAY),
      entry("50.00", DAY, payment("50.00"), reversal="false"),
    )
    assert pick(result, "skipped_entries", "rejected_deposits") == (5, 0)
    assert [d["amount"] for d in result["deposits"]] == [50]
    assert issues(result) == [(2, "info"), (5, "info")]

  def test_warns_when_the_batch_states_another_number_of_payments(self) -> None:
    result = one(entry("50.00", DAY, payment("50.00"), batch_count=3))
    assert (len(result["deposits"]), issues(result)) == (1, [(1, "warning")])

  def test_names_the_receiving_bankgiro_only_when_the_entry_has_exactly_one(self) -> None:
    unnamed = entry("50.00", DAY, payment("50.00", receiver_bankgiro=None))
    assert one(unnamed)["deposits"][0]["bankgiro"] is None
    typed = one(unnamed, bban=OWN_BBAN, giro_typed=OWN_BG_DIGITS)["deposits"][0]
    assert pick(typed, "bankgiro", "account", "bank_account") == (OWN_BG, {"iban": None, "clearing": None, "account_number": OWN_BBAN}, OWN_BBAN)
    two = one(entry("150.00", DAY, payment("50.00"), payment("100.00", receiver_bankgiro=OTHER_BG_DIGITS)))
    assert two["deposits"][0]["bankgiro"] is None
    other = one(entry("50.00", DAY, payment("50.00", receiver_bankgiro=OTHER_BG_DIGITS)))
    assert other["deposits"][0]["bankgiro"] == OTHER_BG

  def test_gives_the_payer_account_as_printed_and_never_a_private_id_as_an_organisation_number(self) -> None:
    paid = payment("50.00", payer_name="Anna Andersson", payer_iban="SE3550000000054910000003", payer_org="12345")
    [read] = one(entry("50.00", DAY, paid))["deposits"][0]["payments"]
    assert pick(read, "payer_bankgiro", "payer_org_number") == ("SE3550000000054910000003", None)

  def test_reads_each_notification_under_its_own_account(self) -> None:
    first = notification(entry("10.00", DAY, payment("10.00")))
    second = notification(entry("20.00", "2026-12-03", payment("20.00")), iban=None)
    result = parse_camt054(document(first, second))
    assert pick(result, "date_from", "date_to") == (DAY, "2026-12-03")
    assert [d["account"] for d in result["deposits"]] == [{"iban": OWN_IBAN, "clearing": None, "account_number": None}, None]

  def test_reads_the_account_from_its_own_id_never_from_its_owner(self) -> None:
    unnamed = entry("10.00", DAY, payment("10.00", receiver_bankgiro=None))
    owner = ("Bolag 123 4567 AB", "5560160680")
    # An IBAN account: the owner's organisation number is not an account number.
    [owned] = one(unnamed, owner=owner)["deposits"]
    assert pick(owned, "account", "bankgiro") == ({"iban": OWN_IBAN, "clearing": None, "account_number": None}, None)
    # An account typed BGNR with no name of its own: the owner's name is not a bankgiro.
    [typed] = one(unnamed, owner=owner, iban=None, giro_typed="")["deposits"]
    assert pick(typed, "account", "bankgiro") == (None, None)

  def test_says_so_when_the_file_is_cut_short_and_still_reads_the_notifications_it_holds_whole(self) -> None:
    whole = document(notification(entry("10.00", DAY, payment("10.00"))), notification(entry("20.00", "2026-12-02", payment("20.00"))))
    result = parse_camt054(whole[: whole.rindex("<Ntry>") + 40])
    assert [d["amount"] for d in result["deposits"]] == [10]
    assert issues(result) == [(0, "warning")]
    assert "avkortad" in result["issues"][0]["message"]
    assert parse_camt054(whole)["issues"] == []

  def test_reports_a_file_with_no_entries(self) -> None:
    result = one()
    assert (result["deposits"], issues(result)) == ([], [(0, "error")])
