"""Port of src/lib/salary/__tests__/pain001.test.ts (17 cases): the salary pain.001.001.03 generator. Its bytes are
pinned by tests/parity/salary/pain001; these cases name the structural rules one by one."""

import re
from typing import Any

import pytest
from api.salary.payment.bank_account import PayeeAccountError
from api.salary.payment.pain001_generator import generate_pain001

COMPANY: Any = {"name": "Test AB", "orgNumber": "556123-4567", "iban": "SE1234567890123456789012", "bic": "ESSESESS"}
EMPLOYEES = [
  {"name": "Anna Andersson", "clearingNumber": "5678", "bankAccountNumber": "1234567890", "netSalary": 28000},
  {"name": "Erik Eriksson", "clearingNumber": "1234", "bankAccountNumber": "9876543210", "netSalary": 32000},
]
OPTIONS: Any = {"messageId": "GNUBOK-5561234567-2026-04", "paymentDate": "2026-04-25", "periodLabel": "2026-04"}


def xml(company: Any = COMPANY, employees: list[dict[str, Any]] = EMPLOYEES, options: Any = OPTIONS) -> str:
  return generate_pain001(company, employees, options)


class TestGeneratePain001:
  def test_generates_valid_xml_structure(self) -> None:
    out = xml()
    assert '<?xml version="1.0" encoding="UTF-8"?>' in out
    assert "pain.001.001.03" in out
    assert "<CstmrCdtTrfInitn>" in out
    assert "</Document>" in out

  def test_includes_group_header_with_correct_counts(self) -> None:
    out = xml()
    assert "<NbOfTxs>2</NbOfTxs>" in out
    assert "<CtrlSum>60000.00</CtrlSum>" in out

  def test_includes_company_details(self) -> None:
    out = xml()
    assert "<Nm>Test AB</Nm>" in out
    assert "ESSESESS" in out

  def test_identifies_the_debtor_by_its_own_iban_and_org_number(self) -> None:
    out = xml()
    assert "<IBAN>SE1234567890123456789012</IBAN>" in out
    assert "<Othr><Id>5561234567</Id></Othr>" in out

  def test_omits_the_org_id_blocks_when_the_org_number_is_missing(self) -> None:
    assert "<OrgId>" not in xml({**COMPANY, "orgNumber": ""})

  def test_marks_the_batch_as_salary_with_sala_and_nothing_else_in_pmttpinf(self) -> None:
    out = xml()
    assert "<CtgyPurp><Cd>SALA</Cd></CtgyPurp>" in out
    # SvcLvl SEPA means an EUR SEPA credit transfer: never valid for domestic SEK salaries.
    assert "<SvcLvl>" not in out
    assert "SEPA" not in out

  def test_includes_per_employee_credit_transfers(self) -> None:
    out = xml()
    assert "<Nm>Anna Andersson</Nm>" in out
    assert '<InstdAmt Ccy="SEK">28000.00</InstdAmt>' in out
    assert "<Nm>Erik Eriksson</Nm>" in out
    assert '<InstdAmt Ccy="SEK">32000.00</InstdAmt>' in out

  def test_addresses_employees_with_sesba_clearing_and_bban_account_without_clearing(self) -> None:
    out = xml()
    assert "<ClrSysId><Cd>SESBA</Cd></ClrSysId>" in out
    assert "<MmbId>5678</MmbId>" in out
    assert "<MmbId>1234</MmbId>" in out
    assert "<Id>1234567890</Id>" in out
    assert "<Id>9876543210</Id>" in out
    assert "<SchmeNm><Cd>BBAN</Cd></SchmeNm>" in out
    assert "56781234567890" not in out
    assert "12349876543210" not in out

  def test_places_cdtragt_before_cdtr_within_each_transaction(self) -> None:
    out = xml(employees=[EMPLOYEES[0]])
    agt = out.find("<CdtrAgt>")
    cdtr = out.find("<Cdtr>")
    assert agt > -1
    assert cdtr > -1
    assert agt < cdtr

  def test_splits_a_swedbank_5_digit_clearing_the_same_way_as_the_lb_file(self) -> None:
    out = xml(employees=[{"name": "Sara Svensson", "clearingNumber": "83279", "bankAccountNumber": "1234567890", "netSalary": 30000}])
    assert "<MmbId>8327</MmbId>" in out
    assert "<Id>91234567890</Id>" in out

  def test_strips_the_duplicated_clearing_prefix_from_a_nordea_personkonto(self) -> None:
    out = xml(employees=[{"name": "Nils Nilsson", "clearingNumber": "1708", "bankAccountNumber": "17082042825", "netSalary": 25000}])
    assert "<MmbId>1708</MmbId>" in out
    assert "<Id>2042825</Id>" in out
    assert "<Id>17082042825</Id>" not in out

  def test_throws_on_an_invalid_clearing_number_instead_of_emitting_a_broken_file(self) -> None:
    with pytest.raises(PayeeAccountError, match="Fel Felsson: clearingnumret är ogiltigt"):
      xml(employees=[{"name": "Fel Felsson", "clearingNumber": "123", "bankAccountNumber": "1234567", "netSalary": 20000}])

  def test_omits_remittance_info_entirely(self) -> None:
    out = xml()
    assert "<RmtInf>" not in out
    assert "<Ustrd>" not in out

  def test_keeps_msgid_pmtinfid_and_transaction_ids_within_max35text(self) -> None:
    out = xml(options={**OPTIONS, "messageId": "A-VERY-LONG-WHITELABEL-NAME-5561234567-2026-04"})
    ids = [m.group(2) for m in re.finditer(r"<(MsgId|PmtInfId|InstrId|EndToEndId)>([^<]+)</\1>", out)]
    assert len(ids) > 0
    for value in ids:
      assert len(value) <= 35
    # The per-transaction counter must survive truncation intact.
    assert re.search(r"<EndToEndId>[^<]*-TX0001</EndToEndId>", out)
    assert re.search(r"<EndToEndId>[^<]*-TX0002</EndToEndId>", out)

  def test_includes_payment_date(self) -> None:
    assert "<ReqdExctnDt>2026-04-25</ReqdExctnDt>" in xml()

  def test_escapes_xml_special_characters(self) -> None:
    out = xml({**COMPANY, "name": "Test & Sons <AB>"})
    assert "Test &amp; Sons &lt;AB&gt;" in out
    assert "Test & Sons <AB>" not in out

  def test_formats_amounts_with_2_decimal_places(self) -> None:
    out = xml(employees=[{"name": "Test", "clearingNumber": "1234", "bankAccountNumber": "56789", "netSalary": 28333.33}])
    assert "28333.33" in out
