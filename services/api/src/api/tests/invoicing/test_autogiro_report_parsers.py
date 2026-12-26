"""Port of src/lib/invoices/autogiro/__tests__/reports.test.ts (16)."""

from decimal import Decimal

from api.invoices.autogiro_records import AutogiroBankAccount
from api.invoices.autogiro_report_parsers import (
  AutogiroInternetBankMandate,
  AutogiroMandateNotice,
  AutogiroRefund,
  AutogiroRegisteredMandate,
  AutogiroRejectedPayment,
  AutogiroReportDetection,
  detect_autogiro_report,
  parse_autogiro_report,
  parse_internet_bank_mandates,
  parse_mandate_notice,
  parse_mandate_register,
  parse_payment_specification,
  parse_rejected_payments,
)
from api.invoices.autogiro_seal import seal_autogiro_file
from api.payment_files.service import format_bankgiro_number
from api.tests.invoicing.autogiro_report_records import record, report_file, report_opening, zero
from api.tests.invoicing.test_autogiro_files import CUSTOMER_NUMBER, PAYEE_BG_DIGITS, PAYER_BG_DIGITS, TEST_KEY

BG10 = zero(PAYEE_BG_DIGITS, 10)
PAYEE_BG = format_bankgiro_number(PAYEE_BG_DIGITS)
ACCOUNT = AutogiroBankAccount("5000", "1234567")


def payment(tk: str, day: str, payer: str, ore: int, reference: str, status: str) -> str:
  """A Betalningsspecifikation TK82/TK32: payment day, payer, öre, reference and status code."""
  return record(tk, (3, day), (11, "0"), (16, zero(payer, 16)), (32, zero(ore, 12)), (44, BG10), (54, reference), (80, status))


def batch(tk: str, day: str, serial: str, ore: int, count: int) -> str:
  """A TK15, TK16 or TK17: account, day, serial, öre and count."""
  return record(tk, (3, zero("50001234567", 35)), (38, day), (46, serial), (51, zero(ore, 18)), (72, zero(count, 8)))


def specification_end(tk15: int, tk82: int, tk16: int = 0, tk32: int = 0, tk17: int = 0, tk77: int = 0) -> str:
  counts = ((15, zero(tk15, 6)), (21, zero(tk82, 12)), (33, zero(tk16, 6)), (39, zero(tk32, 12)), (51, zero(tk17, 6)), (57, zero(tk77, 12)))
  return record("09", (3, "20261030"), (11, "9900"), *counts)


SPECIFICATION = report_file(
  report_opening("BET. SPEC & STOPP TK"),
  batch("15", "20261030", "00012", 150050 + 49900, 2),
  payment("82", "20261030", "1001", 150050, "1001234", "0"),
  payment("82", "20261030", "1002", 49900, "1002232", "0"),
  payment("82", "20261030", "1003", 30000, "1003230", "1"),
  batch("17", "20261030", "00013", 49900, 1),
  record(
    "77",
    (3, "20260930"),
    (11, "0"),
    (16, zero("1002", 16)),
    (32, zero(49900, 12)),
    (44, BG10),
    (54, "0999236"),
    (70, "20261029"),
    (78, "02"),
  ),
  specification_end(tk15=1, tk82=2, tk17=1, tk77=1),
)


class TestParsePaymentSpecification:
  def test_reads_each_deposit_with_its_completed_and_stopped_debits_and_refunds_with_their_origin(self) -> None:
    result = parse_payment_specification(SPECIFICATION)

    assert result.issues == []
    assert result.sealed is False
    [section] = result.sections
    assert (section.customer_number, section.bankgiro, section.written_on) == (CUSTOMER_NUMBER, PAYEE_BG, "2026-10-30")
    [deposit] = section.deposits
    assert (deposit.date, deposit.serial, deposit.bank_account) == ("2026-10-30", "00012", "50001234567")
    assert (deposit.amount, deposit.balanced) == (Decimal("1999.5"), True)
    assert [(d.payer_number, d.amount, d.reference, d.status, d.completed) for d in deposit.debits] == [
      ("1001", Decimal("1500.5"), "1001234", "0", True),
      ("1002", Decimal(499), "1002232", "0", True),
      ("1003", Decimal(300), "1003230", "1", False),
    ]
    assert section.refunds == [
      AutogiroRefund(
        line=7,
        date="2026-10-29",
        amount=Decimal(499),
        payer_number="1002",
        original_date="2026-09-30",
        original_amount=Decimal(499),
        original_reference="0999236",
        reason_code="02",
      )
    ]

  def test_marks_a_deposit_whose_completed_debits_do_not_add_up_as_unbalanced(self) -> None:
    result = parse_payment_specification(SPECIFICATION.replace(zero(150050 + 49900, 18), zero(150050 + 49901, 18)))

    assert result.sections[0].deposits[0].balanced is False
    [issue] = result.issues
    assert (issue["line"], issue["severity"]) == (2, "error")
    assert issue["message"] == "Insättningen stämmer inte med sina genomförda betalningar (2 st, 199950 öre mot 2 st, 199951 öre)."

  def test_refuses_a_debit_outside_a_deposit_and_warns_when_the_end_record_counts_differently(self) -> None:
    result = parse_payment_specification(
      report_file(
        report_opening("BET. SPEC & STOPP TK"),
        payment("82", "20261030", "1001", 100, "1", "0"),
        batch("15", "20261030", "00001", 100, 1),
        payment("82", "20261030", "1001", 100, "1", "0"),
        specification_end(tk15=2, tk82=1),
      )
    )

    assert [(i["line"], i["severity"]) for i in result.issues] == [(2, "error"), (5, "warning")]
    assert result.sections[0].deposits[0].balanced is True

  def test_reads_a_file_bankgirot_sealed_the_same_way_and_says_so(self) -> None:
    result = parse_payment_specification(seal_autogiro_file(SPECIFICATION, TEST_KEY, "2026-10-30"))

    assert result.sealed is True
    assert result.issues == []
    assert result.sections[0].deposits[0].amount == Decimal("1999.5")

  def test_reports_a_file_that_ends_without_its_end_record(self) -> None:
    result = parse_payment_specification(
      report_file(
        report_opening("BET. SPEC & STOPP TK"),
        batch("15", "20261030", "00001", 100, 1),
        payment("82", "20261030", "1", 100, "1", "0"),
      )
    )
    assert len(result.sections[0].deposits) == 1
    assert result.issues == [{"line": 0, "severity": "error", "message": "Filen slutar utan slutpost (TK09)."}]


class TestParseMandateNotice:
  @staticmethod
  def notice(records: list[str], stated: int) -> str:
    end = record("09", (3, "20261030"), (11, "9900"), (15, zero(stated, 7)))
    return report_file(report_opening("AG-MEDAVI"), *records, end)

  @staticmethod
  def tk73(payer: str, account: str, identity: str, info: str, comment: str) -> str:
    return record("73", (3, BG10), (13, zero(payer, 16)), (29, account), (45, identity), (62, info), (64, comment), (66, "20261029"))

  def test_reads_new_and_cancelled_mandates_with_account_identity_and_the_manual_text_for_each_code(self) -> None:
    result = parse_mandate_notice(
      self.notice(
        [
          self.tk73("1001", "5000000001234567", "190001010000", "04", "32"),
          self.tk73("1002", " " * 16, " " * 12, "03", "33"),
          self.tk73(PAYER_BG_DIGITS, "0" * 16, "995566778899", "46", "02"),
        ],
        3,
      )
    )

    assert result.issues == []
    first, cancelled, from_bankgiro = result.sections[0].mandates
    assert first == AutogiroMandateNotice(
      line=2,
      payer_number="1001",
      bank_account=ACCOUNT,
      identity_number="190001010000",
      information_code="04",
      comment_code="32",
      information="Nyupplägg, initierat av betalningsmottagaren.",
      comment="Nytt medgivande.",
      action_date="2026-10-29",
    )
    assert (cancelled.payer_number, cancelled.bank_account, cancelled.identity_number) == ("1002", None, None)
    assert (cancelled.information_code, cancelled.comment) == ("03", "Makulerad.")
    assert (from_bankgiro.payer_number, from_bankgiro.bank_account) == (PAYER_BG_DIGITS, None)
    assert (from_bankgiro.identity_number, from_bankgiro.information_code) == ("5566778899", "46")

  def test_warns_when_the_end_record_counts_another_number_of_records(self) -> None:
    result = parse_mandate_notice(self.notice([self.tk73("1", " " * 16, " " * 12, "03", "33")], 2))
    assert result.issues == [{"line": 3, "severity": "warning", "message": "Slutposten anger 2 poster, avsnittet innehåller 1."}]


class TestParseRejectedPayments:
  @staticmethod
  def rejected(tk: str, payer: str, ore: int, comment: str) -> str:
    return record(tk, (3, "20261030"), (11, "0"), (15, zero(payer, 16)), (31, zero(ore, 12)), (43, "1001234"), (59, comment))

  @staticmethod
  def end(debits: int, debit_ore: int) -> str:
    sums = ((15, zero(0, 6)), (21, zero(0, 12)), (33, zero(debits, 6)), (39, zero(debit_ore, 12)))
    return record("09", (3, "20261030"), (11, "9900"), *sums)

  def test_reads_each_rejected_debit_with_its_comment_code_one_position_left_of_the_specification_layout(self) -> None:
    result = parse_rejected_payments(report_file(report_opening("AVVISADE BET UPPDR"), self.rejected("82", "1001", 150050, "01"), self.end(1, 150050)))

    assert result.issues == []
    assert result.sections[0].payments == [
      AutogiroRejectedPayment(
        line=2,
        direction="debit",
        date="2026-10-30",
        payer_number="1001",
        amount=Decimal("1500.5"),
        reference="1001234",
        comment_code="01",
        comment="Utgår, medgivande saknas.",
      )
    ]

  def test_reports_an_end_record_whose_sums_differ(self) -> None:
    result = parse_rejected_payments(report_file(report_opening("AVVISADE BET UPPDR"), self.rejected("82", "1001", 150050, "13"), self.end(1, 150051)))
    assert [(i["line"], i["severity"]) for i in result.issues] == [(3, "error")]


class TestParseInternetBankMandates:
  def test_reads_each_mandate_with_the_payer_text_name_address_postal_code_and_city(self) -> None:
    result = parse_internet_bank_mandates(
      report_file(
        record("51", (3, "20261030"), (11, "9900"), (15, BG10), (25, "AG-EMEDGIV")),
        record("52", (3, BG10), (13, zero("1001", 16)), (29, "5000000001234567"), (45, "190001010000"), (62, "0")),
        record("53", (3, "Elevavgift HT")),
        record("54", (3, "Åsa Öberg"), (39, "c/o Svensson")),
        record("55", (3, "Storgatan 1")),
        record("56", (3, "21134"), (8, "MALMÖ")),
        record("59", (3, "20261030"), (11, "9900"), (15, zero(1, 7))),
      )
    )

    assert result.issues == []
    [section] = result.sections
    assert (section.bankgiro, section.written_on) == (PAYEE_BG, "2026-10-30")
    assert section.mandates == [
      AutogiroInternetBankMandate(
        line=2,
        payer_number="1001",
        bank_account=ACCOUNT,
        identity_number="190001010000",
        message_type="new",
        information="Elevavgift HT",
        name_and_address=["Åsa Öberg", "c/o Svensson", "Storgatan 1"],
        postal_code="21134",
        city="MALMÖ",
      )
    ]


class TestParseMandateRegister:
  @staticmethod
  def entry(payer: str, kind: str, status: str, account: str, changed: str = "00000000") -> str:
    head = ((3, BG10[2:]), (11, "190001010000"), (23, zero(payer, 16)), (39, kind), (40, "26"))
    return record(BG10[:2], *head, (42, "20240115"), (50, changed), (58, status), (65, account))

  def test_reads_every_mandate_bankgirot_holds_so_existing_mandates_come_along_without_retyping(self) -> None:
    result = parse_mandate_register(report_file(self.entry("1001", "1", "1", "5000000001234567"), self.entry("1002", "2", "2", " " * 16, "20260301")))

    assert result.issues == []
    first, second = result.mandates
    assert first == AutogiroRegisteredMandate(
      line=1,
      bankgiro=PAYEE_BG,
      identity_number="190001010000",
      payer_number="1001",
      initiated_by="payee",
      last_activity_year="26",
      created_on="2024-01-15",
      changed_on=None,
      status="approved",
      bank_account=ACCOUNT,
    )
    assert (second.payer_number, second.initiated_by, second.changed_on) == ("1002", "internet_bank", "2026-03-01")
    assert (second.status, second.bank_account) == ("pending", None)

  def test_refuses_a_line_that_is_not_a_register_record(self) -> None:
    result = parse_mandate_register(report_file(self.entry("1", "1", "1", "0" * 16), "Kundnummer;Betalarnummer"))
    assert len(result.mandates) == 1
    assert [(i["line"], i["severity"]) for i in result.issues] == [(2, "error")]


class TestDetectAutogiroReport:
  def test_tells_the_reports_apart_by_their_opening_record(self) -> None:
    internet_bank = record("51", (3, "20261030"), (11, "9900"), (15, BG10), (25, "AG-EMEDGIV"))
    assert detect_autogiro_report(SPECIFICATION) == AutogiroReportDetection("payment_specification")
    assert detect_autogiro_report(report_file(report_opening("AG-MEDAVI"))) == AutogiroReportDetection("mandate_notice")
    assert detect_autogiro_report(report_file(report_opening("AVVISADE BET UPPDR"))) == AutogiroReportDetection("rejected_payments")
    assert detect_autogiro_report(report_file(internet_bank)) == AutogiroReportDetection("internet_bank_mandates")
    sealed = seal_autogiro_file(SPECIFICATION, TEST_KEY, "2026-10-30")
    assert detect_autogiro_report(sealed) == AutogiroReportDetection("payment_specification")

  def test_recognises_the_old_layout_and_reports_v1_does_not_read_instead_of_misreading_them(self) -> None:
    old_specification = record("01", (3, "20261030"), (11, "AUTOGIRO"), (19, "9900"), (63, CUSTOMER_NUMBER), (69, BG10))
    old_notice = record("01", (3, "20261030"), (11, "9900"), (15, BG10), (25, "AG-MEDAVI"))
    old_layout = AutogiroReportDetection("unsupported", "old_layout", None)
    assert detect_autogiro_report(report_file(old_specification)) == old_layout
    assert detect_autogiro_report(report_file(old_notice)) == old_layout
    other = detect_autogiro_report(report_file(report_opening("MAKULERING/ÄNDRING")))
    assert other == AutogiroReportDetection("unsupported", "other_report", "MAKULERING/ÄNDRING")

  def test_takes_neither_a_bg_max_file_nor_a_bank_statement_for_an_autogiro_report(self) -> None:
    assert detect_autogiro_report(f"01BGMAX               0120261030101530000000P{' ' * 34}\r\n") is None
    assert detect_autogiro_report("Bokföringsdag;Text;Belopp\n2026-10-30;AUTOGIRO;-499,00") is None
    assert detect_autogiro_report("") is None


class TestParseAutogiroReport:
  def test_parses_what_it_detects_and_hands_back_the_detection_for_the_rest(self) -> None:
    parsed, _ = parse_autogiro_report(SPECIFICATION)
    assert parsed is not None
    assert parsed.kind == "payment_specification"

    old = parse_autogiro_report(report_file(record("01", (3, "20261030"), (11, "AUTOGIRO"))))
    assert old == (None, AutogiroReportDetection("unsupported", "old_layout", None))
