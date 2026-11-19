"""Port of src/lib/payments/__tests__/pain001-supplier.test.ts (23 cases): generateSupplierPain001
(api.transactions.payments.pain001_supplier). The bank-account payee case goes through salary's payeeAccountParts,
faked with the TS function while it is a stub (payments_fakes). Byte parity with Accounted on wider inputs is pinned
by tests/parity/banking/test_parity_api06.py."""

import re
from typing import Any

import pytest
from api.transactions.payments.pain001_supplier import generate_supplier_pain001

DEBTOR: dict[str, Any] = {
  "name": "Testbolaget AB",
  "org_number": "556677-8899",
  "iban": "SE3550000000054910000003",
  "bic": "ESSESESS",
}

OPTIONS = {"message_id": "ACCOUNTED-5566778899-B1A2B3C4D", "created_at": "2026-08-10T12:34:56.789Z"}


def bg_payment(**overrides: Any) -> dict[str, Any]:
  return {
    "payee": {"type": "bankgiro", "bankgiro": "50501055"},
    "payee_name": "Derome Bygg & Industri AB",
    "amount": 737.5,
    "payment_date": "2026-08-15",
    "reference": {"type": "ocr", "value": "12345678"},
    **overrides,
  }


def gen(payments: list[dict[str, Any]], debtor: dict[str, Any] | None = None, options: dict[str, Any] | None = None) -> str:
  return generate_supplier_pain001(debtor or DEBTOR, payments, options or OPTIONS)


def blocks(xml: str, tag: str) -> list[str]:
  return re.findall(rf"<{tag}>[\s\S]*?</{tag}>", xml)


class TestGenerateSupplierPain001:
  def test_is_byte_identical_for_identical_inputs(self) -> None:
    assert gen([bg_payment()]) == gen([bg_payment()])

  def test_derives_credttm_from_created_at_never_the_clock(self) -> None:
    assert "<CreDtTm>2026-08-10T12:34:56Z</CreDtTm>" in gen([bg_payment()])

  def test_carries_no_svclvl_and_no_ctgypurp(self) -> None:
    xml = gen([bg_payment()])
    assert "<SvcLvl>" not in xml
    assert "<CtgyPurp>" not in xml

  def test_addresses_a_bankgiro_payee_through_bankgirot(self) -> None:
    xml = gen([bg_payment()])
    assert "<ClrSysId><Cd>SESBA</Cd></ClrSysId>" in xml
    assert "<MmbId>9900</MmbId>" in xml
    assert "<Id>50501055</Id>" in xml
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in xml

  def test_addresses_a_plusgiro_payee_via_sesba_9960_with_bban_scheme(self) -> None:
    xml = gen([bg_payment(payee={"type": "plusgiro", "plusgiro": "1234567"})])
    assert "<MmbId>9960</MmbId>" in xml
    assert "<Id>1234567</Id>" in xml
    assert "<SchmeNm><Cd>BBAN</Cd></SchmeNm>" in xml

  def test_addresses_a_bank_account_payee_via_its_clearing_with_the_salary_routing_rules(self) -> None:
    # Swedbank 5-digit clearing: 5th digit shifts into the account.
    xml = gen([bg_payment(payee={"type": "bank_account", "clearing": "83279", "account": "123456789"})])
    assert "<MmbId>8327</MmbId>" in xml
    assert "<Id>9123456789</Id>" in xml
    assert "<SchmeNm><Cd>BBAN</Cd></SchmeNm>" in xml

  def test_renders_exactly_one_structured_scor_reference_with_the_remitted_amount(self) -> None:
    xml = gen([bg_payment()])
    assert len(re.findall("<CdtrRefInf>", xml)) == 1
    assert "<CdOrPrtry><Cd>SCOR</Cd></CdOrPrtry>" in xml
    assert "<Ref>12345678</Ref>" in xml
    # Swedbank MIG (Validex PFH_217): Strd must carry RfrdDocAmt.
    assert '<RmtdAmt Ccy="SEK">737.50</RmtdAmt>' in xml
    assert xml.index("<RfrdDocAmt>") < xml.index("<CdtrRefInf>")
    assert "<Ustrd>" not in xml

  def test_always_carries_the_creditor_postal_country_and_the_initiator_orgid(self) -> None:
    xml = gen([bg_payment()])
    assert "<PstlAdr>" in xml
    assert "<Ctry>SE</Ctry>" in xml
    assert len(re.findall("<OrgId>", xml)) >= 2
    assert "<Othr><Id>5566778899</Id></Othr>" in xml

  def test_refuses_a_debtor_without_an_organisation_number(self) -> None:
    with pytest.raises(ValueError, match="Organisationsnummer"):
      gen([bg_payment()], {**DEBTOR, "org_number": ""})

  def test_debits_the_company_bankgiro_for_bankgiro_payees_and_the_iban_for_others(self) -> None:
    xml = gen([bg_payment(), bg_payment(payee={"type": "plusgiro", "plusgiro": "1234567"}, amount=100)], {**DEBTOR, "bankgiro": "9912346"})
    # Same date, two debit forms -> two PmtInf groups (Swedbank rule 219: BGNR creditors debit the bankgiro; the
    # plusgiro payment debits the IBAN).
    assert len(re.findall("<PmtInf>", xml)) == 2
    debtor_accounts = blocks(xml, "DbtrAcct")
    assert len(debtor_accounts) == 2
    bgnr = [b for b in debtor_accounts if "BGNR" in b]
    assert len(bgnr) == 1
    assert "<Id>9912346</Id>" in bgnr[0]
    assert len([b for b in debtor_accounts if DEBTOR["iban"] in b]) == 1

  def test_keeps_everything_on_the_iban_when_the_company_has_no_bankgiro(self) -> None:
    debtor_accounts = blocks(gen([bg_payment()]), "DbtrAcct")
    assert len(debtor_accounts) == 1
    assert f"<IBAN>{DEBTOR['iban']}</IBAN>" in debtor_accounts[0]
    assert "BGNR" not in debtor_accounts[0]

  def test_carries_the_creditor_address_on_the_bgnr_path_too(self) -> None:
    creditor = blocks(gen([bg_payment(payee_city="Veddige")], {**DEBTOR, "bankgiro": "9912346"}), "Cdtr")[0]
    assert "<TwnNm>Veddige</TwnNm>" in creditor
    assert "<Ctry>SE</Ctry>" in creditor

  def test_carries_the_supplier_town_on_iban_debited_payments_when_known(self) -> None:
    creditor = blocks(gen([bg_payment(payee_city="Göteborg")]), "Cdtr")[0]
    assert "<TwnNm>Göteborg</TwnNm>" in creditor
    assert creditor.index("<TwnNm>") < creditor.index("<Ctry>")

  def test_carries_the_company_town_on_the_debtor_when_known(self) -> None:
    debtor_block = blocks(gen([bg_payment()], {**DEBTOR, "city": "Stockholm"}), "Dbtr")[0]
    assert "<TwnNm>Stockholm</TwnNm>" in debtor_block
    assert debtor_block.index("<PstlAdr>") < debtor_block.index("<Id>")

  def test_transliterates_disallowed_characters_in_names(self) -> None:
    assert "<Nm>Demokafe + Creme AB</Nm>" in gen([bg_payment(payee_name="Demokafé & Crème AB")])

  def test_folds_decomposed_unicode_before_transliterating(self) -> None:
    # 'e' + combining acute (U+0301) and 'A' + combining ring (U+030A): NFC folds them to é and Å, which then map per
    # the MIG set.
    assert "<Nm>Cafe Ångby</Nm>" in gen([bg_payment(payee_name="Cafe\u0301 A\u030angby")])

  def test_renders_an_invoice_number_reference_as_unstructured_text_truncated_to_25_chars(self) -> None:
    xml = gen([bg_payment(reference={"type": "invoice_number", "value": "F-12345678901234567890123456789"})])
    assert "<Ustrd>F-12345678901234567890123</Ustrd>" in xml
    assert "<Strd>" not in xml

  def test_groups_payments_into_one_pmtinf_per_distinct_execution_date_dates_ascending(self) -> None:
    xml = gen(
      [
        bg_payment(payment_date="2026-08-20", amount=100),
        bg_payment(payment_date="2026-08-15", amount=200),
        bg_payment(payment_date="2026-08-20", amount=300),
      ]
    )
    assert len(re.findall("<PmtInf>", xml)) == 2
    first15 = xml.find("<ReqdExctnDt>2026-08-15</ReqdExctnDt>")
    first20 = xml.find("<ReqdExctnDt>2026-08-20</ReqdExctnDt>")
    assert first15 > -1
    assert first20 > first15
    # Group control sums: 200.00 for the 15th, 400.00 for the 20th, 600.00 total.
    assert "<CtrlSum>600.00</CtrlSum>" in xml
    assert "<CtrlSum>200.00</CtrlSum>" in xml
    assert "<CtrlSum>400.00</CtrlSum>" in xml
    # The tx counter runs across groups so ids stay unique file-wide.
    for tx in ("-TX0001", "-TX0002", "-TX0003"):
      assert tx in xml
    assert re.search(r"<PmtInfId>[^<]*-P1</PmtInfId>", xml)
    assert re.search(r"<PmtInfId>[^<]*-P2</PmtInfId>", xml)

  def test_maps_ampersands_to_plus_per_the_mig_character_set(self) -> None:
    xml = gen([bg_payment(payee_name="Derome Bygg & Industri Åängö AB")])
    assert "<Nm>Derome Bygg + Industri Åängö AB</Nm>" in xml

  def test_keeps_all_ids_within_max35text_with_the_suffix_intact(self) -> None:
    xml = gen([bg_payment()], options={**OPTIONS, "message_id": "X" * 60})
    ids = [m.group(2) for m in re.finditer(r"<(MsgId|PmtInfId|InstrId|EndToEndId)>([^<]+)</\1>", xml)]
    assert len(ids) > 0
    assert all(len(i) <= 35 for i in ids)
    assert "-TX0001</InstrId>" in xml

  def test_formats_amounts_with_two_decimals_and_a_dot_separator(self) -> None:
    assert '<InstdAmt Ccy="SEK">199.29</InstdAmt>' in gen([bg_payment(amount=199.291)])

  def test_control_sums_equal_the_sum_of_the_rendered_amounts_not_the_raw_floats(self) -> None:
    # Raw floats: 0.014 + 0.014 = 0.028 -> rounded once = 0.03, but each InstdAmt renders as 0.01. Banks reject
    # CtrlSum != sum(InstdAmt).
    xml = gen([bg_payment(amount=0.014), bg_payment(amount=0.014)])
    assert len(re.findall(r'<InstdAmt Ccy="SEK">0\.01</InstdAmt>', xml)) == 2
    assert "<CtrlSum>0.02</CtrlSum>" in xml
    assert "<CtrlSum>0.03</CtrlSum>" not in xml

  def test_refuses_an_empty_batch(self) -> None:
    with pytest.raises(ValueError):
      gen([])

  def test_an_astral_character_becomes_two_question_marks(self) -> None:
    """The TS regex has no `u` flag, so it replaces each UTF-16 code unit (not in the TS file; pins the port)."""
    assert "<Nm>Glass ?? AB</Nm>" in gen([bg_payment(payee_name="Glass 🍦 AB")])
