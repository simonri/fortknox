"""Port of src/lib/payments/__tests__/pain001-supplier.test.ts (54 its): generateSupplierPain001
(api.transactions.payments.pain001_supplier). Byte parity with Accounted on wider inputs is pinned
by tests/parity/banking/test_parity_api06.py."""

import hashlib
import re
from typing import Any
from xml.etree import ElementTree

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


# ============================================================
# Structure helpers
# ============================================================


def parse(xml: str) -> ElementTree.Element:
  """The generated document without its namespace, so elements read by their plain name."""
  return ElementTree.fromstring(re.sub(r' xmlns(:\w+)?="[^"]*"| xsi:\w+="[^"]*"', "", xml).encode())


def names(node: ElementTree.Element) -> list[str]:
  return [child.tag for child in node]


def shape(node: ElementTree.Element) -> str:
  """Element names only, nested: "DbtrAcct(Id(IBAN),Ccy)"."""
  return f"{node.tag}({','.join(shape(child) for child in node)})" if len(node) else node.tag


def find(node: ElementTree.Element, tag: str) -> ElementTree.Element:
  return next(node.iter(tag))


def texts(node: ElementTree.Element, tag: str) -> list[str]:
  return [(n.text or "").strip() for n in node.iter(tag)]


def block(xml: str, tag: str) -> str:
  return blocks(xml, tag)[0]


IBAN_DEBIT = "DbtrAcct(Id(IBAN),Ccy)"
BANKGIRO_DEBIT = "DbtrAcct(Id(Othr(Id,SchmeNm(Prtry))),Ccy)"
BANK_ID = "Id(OrgId(Othr(Id,SchmeNm(Cd))))"

# The debtor account of Danske Bank's own Swedish samples (Examples v5.3, 2026-08-18).
DANSKE: dict[str, Any] = {
  "name": "Testbolaget AB",
  "org_number": "556677-8899",
  "iban": "SE7212000000012200111878",
  "bic": "DABASESX",
  "bankgiro": "9912346",
}

PLUSGIRO_PAYEE = {"type": "plusgiro", "plusgiro": "1234567"}
BANK_ACCOUNT_PAYEE = {"type": "bank_account", "clearing": "83279", "account": "123456789"}


def mixed_batch() -> list[dict[str, Any]]:
  """Bankgiro, plusgiro and bank account on the 15th, one more bankgiro on the 20th."""
  return [
    bg_payment(amount=100),
    bg_payment(payee=PLUSGIRO_PAYEE, amount=200),
    bg_payment(payee=BANK_ACCOUNT_PAYEE, amount=300),
    bg_payment(amount=400, payment_date="2026-08-20"),
  ]


class TestDebitAccountForBankgiroPayeesFollowsTheDebtorBank:
  def test_danske_bank_debits_a_bankgiro_payee_from_the_iban(self) -> None:
    xml = gen([bg_payment()], DANSKE)
    accounts = blocks(xml, "DbtrAcct")
    assert len(accounts) == 1
    assert f"<IBAN>{DANSKE['iban']}</IBAN>" in accounts[0]
    assert "BGNR" not in accounts[0]
    # The company bankgiro appears nowhere in the file.
    assert DANSKE["bankgiro"] not in xml
    assert "<BIC>DABASESX</BIC>" in block(xml, "DbtrAgt")
    # The payee is still addressed as a bankgiro number.
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in block(xml, "CdtrAcct")

  def test_danske_bank_gets_the_file_a_blanked_company_bankgiro_produces(self) -> None:
    assert gen(mixed_batch(), DANSKE) == gen(mixed_batch(), {**DANSKE, "bankgiro": None})

  def test_danske_bank_gets_one_pmtinf_per_date_in_a_mixed_batch(self) -> None:
    doc = parse(gen(mixed_batch(), DANSKE))
    groups = list(doc.iter("PmtInf"))
    assert [find(g, "ReqdExctnDt").text for g in groups] == ["2026-08-15", "2026-08-20"]
    assert [shape(find(g, "DbtrAcct")) for g in groups] == [IBAN_DEBIT, IBAN_DEBIT]
    assert texts(doc, "IBAN") == [DANSKE["iban"], DANSKE["iban"]]
    # Batch order survives inside the group: bankgiro, plusgiro, bank account.
    assert [texts(g, "MmbId") for g in groups] == [["9900", "9960", "8327"], ["9900"]]
    assert [g.findtext("NbOfTxs") for g in groups] == ["3", "1"]
    assert [g.findtext("CtrlSum") for g in groups] == ["600.00", "400.00"]
    assert find(doc, "GrpHdr").findtext("CtrlSum") == "1000.00"

  def test_swedbank_is_unchanged_bankgiro_payees_debit_the_company_bankgiro_in_their_own_pmtinf(self) -> None:
    groups = list(parse(gen(mixed_batch(), {**DANSKE, "bic": "SWEDSESS"})).iter("PmtInf"))
    # (15th, IBAN), (15th, bankgiro), (20th, bankgiro): sorted by date, then form.
    assert [shape(find(g, "DbtrAcct")) for g in groups] == [IBAN_DEBIT, BANKGIRO_DEBIT, BANKGIRO_DEBIT]
    assert [texts(g, "MmbId") for g in groups] == [["9960", "8327"], ["9900"], ["9900"]]
    bankgiro_debtor = find(groups[1], "DbtrAcct")
    assert texts(bankgiro_debtor, "Id")[1] == "9912346"
    assert texts(bankgiro_debtor, "Prtry") == ["BGNR"]

  @pytest.mark.parametrize("bic", ["DABASESXXXX", "dabasesx", " DABASESX ", "dabasesxxxx", "DABA SESX", "\tDabaSesx\n"])
  def test_reads_danske_bank_from_the_bic_however_it_is_written(self, bic: str) -> None:
    accounts = blocks(gen([bg_payment()], {**DANSKE, "bic": bic}), "DbtrAcct")
    assert len(accounts) == 1
    assert f"<IBAN>{DANSKE['iban']}</IBAN>" in accounts[0]
    assert "BGNR" not in accounts[0]

  @pytest.mark.parametrize("bic", ["NDEASESS", "NDEASESSXXX", "ndeasess", " NDEASESS "])
  def test_nordea_debits_a_bankgiro_payee_from_the_iban(self, bic: str) -> None:
    """Corporate Access Payables Appendix Sweden (2026-10-08) s. 2.3.4: "Bankgiro number is not to be used as a debtors account."""
    xml = gen(mixed_batch(), {**DANSKE, "bic": bic})
    accounts = blocks(xml, "DbtrAcct")
    # One PmtInf per date, each debited from the IBAN.
    assert len(accounts) == 2
    for account in accounts:
      assert f"<IBAN>{DANSKE['iban']}</IBAN>" in account
      assert "BGNR" not in account
    assert DANSKE["bankgiro"] not in xml
    assert xml == gen(mixed_batch(), {**DANSKE, "bic": bic, "bankgiro": None})

  @pytest.mark.parametrize(
    "bic",
    [
      pytest.param("ESSESESS", id="SEB"),
      pytest.param("ESSESESSXXX", id="SEB, 11 characters"),
      pytest.param("HANDSESS", id="Handelsbanken"),
      pytest.param("NDEAFIHH", id="Nordea in Finland"),
      pytest.param("SVEASESS", id="Svea Bank"),
      pytest.param("ELLFSESS", id="Lansforsakringar Bank"),
      pytest.param("XXXXSESS", id="a bank nobody has looked at"),
      pytest.param("DABADKKK", id="Danske Bank in Denmark"),
      pytest.param("DABA", id="a BIC too short to name a bank"),
      pytest.param("", id="no BIC at all"),
    ],
  )
  def test_no_other_bank_changes_the_bankgiro_debit(self, bic: str) -> None:
    accounts = blocks(gen([bg_payment()], {**DANSKE, "bic": bic}), "DbtrAcct")
    assert len(accounts) == 1
    assert "<Id>9912346</Id>" in accounts[0]
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in accounts[0]


def creditor_routing(xml: str) -> list[tuple[str, str, str]]:
  """CdtrAgt member id, CdtrAcct Othr/Id and scheme of every credit transfer, in file order."""
  routing = []
  for tx in parse(xml).iter("CdtTrfTxInf"):
    account = find(tx, "CdtrAcct")
    scheme = next(iter(find(account, "SchmeNm")))
    routing.append((texts(tx, "MmbId")[0], texts(find(account, "Othr"), "Id")[0], f"{scheme.tag} {scheme.text}"))
  return routing


ACCOUNT_PAYEES = [
  {"type": "bank_account", "clearing": "1344", "account": "2045678"},
  {"type": "bank_account", "clearing": "6000", "account": "123456789"},
  {"type": "bank_account", "clearing": "3300", "account": "8001011234"},
  {"type": "bank_account", "clearing": "83279", "account": "123456789"},
]


class TestBankAccountPayeeFollowsTheDebtorBank:
  """crm#1218: the clearing inside the BBAN at Danske Bank (MIG v3.6, 2.80; Appendix C) and Nordea (Appendix Sweden s. 2.3.5)."""

  @pytest.mark.parametrize("bic", ["DABASESX", "NDEASESS", "ndeasessxxx"])
  def test_clearing_and_account_in_cdtracct_the_clearing_kept_in_cdtragt(self, bic: str) -> None:
    assert creditor_routing(gen([bg_payment(payee=p) for p in ACCOUNT_PAYEES], {**DANSKE, "bic": bic})) == [
      ("1344", "13442045678", "Cd BBAN"),
      ("6000", "6000123456789", "Cd BBAN"),
      ("3300", "33008001011234", "Cd BBAN"),
      ("8327", "832790123456789", "Cd BBAN"),
    ]

  @pytest.mark.parametrize("bic", ["DABASESX", "NDEASESS"])
  def test_bankgiro_and_plusgiro_payees_are_unchanged_in_the_same_file(self, bic: str) -> None:
    assert creditor_routing(gen(mixed_batch(), {**DANSKE, "bic": bic})) == [
      ("9900", "50501055", "Prtry BGNR"),
      ("9960", "1234567", "Cd BBAN"),
      ("8327", "832790123456789", "Cd BBAN"),
      ("9900", "50501055", "Prtry BGNR"),
    ]

  @pytest.mark.parametrize("bic", ["ESSESESS", "HANDSESS", "SWEDSESS", "SVEASESS", "DABADKKK"])
  def test_every_other_bank_keeps_the_account_without_the_clearing(self, bic: str) -> None:
    routing = creditor_routing(gen([bg_payment(payee=p) for p in ACCOUNT_PAYEES], {**DANSKE, "bic": bic}))
    assert [(member, account) for member, account, _ in routing] == [
      ("1344", "2045678"),
      ("6000", "123456789"),
      ("3300", "8001011234"),
      ("8327", "9123456789"),
    ]


class TestDanskeBankBankgiroPaymentAgainstTheBankSample:
  """Danske Bank "Supported payment types and examples" v5.3 (2026-08-18): the samples "Swedish Bankgiro payment - OCR reference"
  and "Swedish account transfer with Bankgiro Alias - structured reference (reference)" share the element structure transcribed
  here. Element order is fixed by the pain.001.001.03 schema."""

  SAMPLE_PMTINF = ("PmtInfId", "PmtMtd", "PmtTpInf", "ReqdExctnDt", "Dbtr", "DbtrAcct", "DbtrAgt", "CdtTrfTxInf")
  SAMPLE_CDTTRFTXINF = ("PmtId", "Amt", "CdtrAgt", "Cdtr", "CdtrAcct", "RmtInf")

  @pytest.fixture
  def doc(self) -> ElementTree.Element:
    return parse(gen([bg_payment(payee_city="Solna")], {**DANSKE, "city": "Stockholm"}))

  def test_states_the_debtor_account_and_agent_as_the_sample_does_in_the_sample_order(self, doc: ElementTree.Element) -> None:
    pmt_inf = find(doc, "PmtInf")
    ours = names(pmt_inf)
    # Our PmtInf, in schema order (BtchBookg, NbOfTxs and CtrlSum are optional extras).
    assert ours == ["PmtInfId", "PmtMtd", "BtchBookg", "NbOfTxs", "CtrlSum", "ReqdExctnDt", "Dbtr", "DbtrAcct", "DbtrAgt", "CdtTrfTxInf"]
    # Every element of the sample, in the sample's order, except PmtTpInf (SvcLvl NURG): the generator omits it there. A known
    # difference from Danske's samples, not something this test clears.
    assert [n for n in ours if n in self.SAMPLE_PMTINF] == [n for n in self.SAMPLE_PMTINF if n != "PmtTpInf"]

    dbtr_acct = find(pmt_inf, "DbtrAcct")
    assert shape(dbtr_acct) == IBAN_DEBIT
    assert texts(dbtr_acct, "IBAN") == [DANSKE["iban"]]
    assert texts(dbtr_acct, "Ccy") == ["SEK"]

    # The sample adds FinInstnId/PstlAdr/Ctry after the BIC; the BIC is what the guide requires.
    dbtr_agt = find(pmt_inf, "DbtrAgt")
    assert shape(dbtr_agt) == "DbtrAgt(FinInstnId(BIC))"
    assert texts(dbtr_agt, "BIC") == ["DABASESX"]

  def test_addresses_the_bankgiro_payee_and_its_ocr_reference_as_the_sample_does(self, doc: ElementTree.Element) -> None:
    tx = find(doc, "CdtTrfTxInf")
    assert names(tx) == list(self.SAMPLE_CDTTRFTXINF)

    cdtr_acct = find(tx, "CdtrAcct")
    assert shape(cdtr_acct) == "CdtrAcct(Id(Othr(Id,SchmeNm(Prtry))))"
    assert texts(cdtr_acct, "Prtry") == ["BGNR"]
    assert texts(cdtr_acct, "Id")[1] == "50501055"

    strd = find(tx, "Strd")
    cdtr_ref_inf = find(strd, "CdtrRefInf")
    assert shape(cdtr_ref_inf) == "CdtrRefInf(Tp(CdOrPrtry(Cd)),Ref)"
    assert texts(cdtr_ref_inf, "Cd") == ["SCOR"]
    assert texts(cdtr_ref_inf, "Ref") == ["12345678"]
    # The generator also states RfrdDocAmt (Swedbank rule 217); the schema puts it before CdtrRefInf.
    assert names(strd) == ["RfrdDocAmt", "CdtrRefInf"]


# Swedbank's own example ids.
SWEDBANK: dict[str, Any] = {
  "name": "Testbolaget AB",
  "org_number": "556677-8899",
  "iban": "SE3550000000054910000003",
  "bic": "SWEDSESS",
  "bankgiro": "9912346",
  "city": "Uppsala",
  "swedbank": {"signer_id": "260637712ORI0003", "corporate_pay_id": "260637712CPO0001"},
}


class TestSwedbankIso2:
  """Swedbank MIG 2.0 pain.001.001.03 (version 2.0.0, 2026-03-09) with Appendix v2.1.0 and the ISO 2.0 example files: the form a
  Swedbank debtor with both Swedbank ids gets (crm#1117)."""

  def test_states_the_signer_id_and_the_corporate_pay_id_both_with_scheme_bank(self) -> None:
    xml = gen([bg_payment()], SWEDBANK)
    initg_pty, dbtr = block(xml, "InitgPty"), block(xml, "Dbtr")
    assert "<Id>260637712ORI0003</Id>" in initg_pty
    assert "<SchmeNm><Cd>BANK</Cd></SchmeNm>" in initg_pty
    assert "<Id>260637712CPO0001</Id>" in dbtr
    assert "<SchmeNm><Cd>BANK</Cd></SchmeNm>" in dbtr
    # The org number Swedbank refused appears nowhere (the MsgId carries its digits).
    assert "5566778899</Id>" not in xml

  def test_marks_every_pmtinf_as_a_supplier_payment_between_ctrlsum_and_reqdexctndt(self) -> None:
    groups = list(parse(gen(mixed_batch(), SWEDBANK)).iter("PmtInf"))
    assert len(groups) == 2
    for group in groups:
      tags = names(group)
      assert tags[:10] == ["PmtInfId", "PmtMtd", "BtchBookg", "NbOfTxs", "CtrlSum", "PmtTpInf", "ReqdExctnDt", "Dbtr", "DbtrAcct", "DbtrAgt"]
      assert set(tags[10:]) == {"CdtTrfTxInf"}
      pmt_tp_inf = find(group, "PmtTpInf")
      assert shape(pmt_tp_inf) == "PmtTpInf(SvcLvl(Cd),CtgyPurp(Cd))"
      assert texts(pmt_tp_inf, "Cd") == ["NURG", "SUPP"]

  def test_debits_the_iban_for_every_payee(self) -> None:
    xml = gen(mixed_batch(), SWEDBANK)
    groups = list(parse(xml).iter("PmtInf"))
    # One PmtInf per date only: MIG 2.0 has no BGNR debtor account form.
    assert [find(g, "ReqdExctnDt").text for g in groups] == ["2026-08-15", "2026-08-20"]
    assert [shape(find(g, "DbtrAcct")) for g in groups] == [IBAN_DEBIT, IBAN_DEBIT]
    assert all("BGNR" not in account for account in blocks(xml, "DbtrAcct"))
    assert SWEDBANK["bankgiro"] not in xml
    # Bankgiro payees are still addressed as bankgiro numbers; the 83279 account payee keeps its five clearing digits.
    assert [texts(g, "MmbId") for g in groups] == [["9900", "9960", "83279"], ["9900"]]

  def test_always_states_the_debtor_address_with_country_se_and_the_town_when_known(self) -> None:
    dbtr = find(parse(gen([bg_payment()], SWEDBANK)), "Dbtr")
    assert shape(dbtr) == f"Dbtr(Nm,PstlAdr(TwnNm,Ctry),{BANK_ID})"
    assert texts(dbtr, "TwnNm") == ["Uppsala"]

    without_town = find(parse(gen([bg_payment()], {**SWEDBANK, "city": None})), "Dbtr")
    assert shape(without_town) == f"Dbtr(Nm,PstlAdr(Ctry),{BANK_ID})"
    assert texts(without_town, "Ctry") == ["SE"]

  @pytest.mark.parametrize("bic", ["SWEDSESS", "swedsessxxx", " SWEDSESSXXX "])
  def test_names_the_debtor_agent_swedsess_with_country_se(self, bic: str) -> None:
    dbtr_agt = find(parse(gen([bg_payment()], {**SWEDBANK, "bic": bic})), "DbtrAgt")
    assert shape(dbtr_agt) == "DbtrAgt(FinInstnId(BIC,PstlAdr(Ctry)))"
    assert texts(dbtr_agt, "BIC") == ["SWEDSESS"]
    assert texts(dbtr_agt, "Ctry") == ["SE"]

  def test_addresses_a_plusgiro_payee_with_the_pgnr_proprietary_code(self) -> None:
    xml = gen([bg_payment(payee=PLUSGIRO_PAYEE)], SWEDBANK)
    cdtr_acct = block(xml, "CdtrAcct")
    assert "<Id>1234567</Id>" in cdtr_acct
    assert "<SchmeNm><Prtry>PGNR</Prtry></SchmeNm>" in cdtr_acct
    assert "BBAN" not in cdtr_acct
    assert "<MmbId>9960</MmbId>" in xml

  def test_keeps_a_4_digit_clearing_in_the_separate_form(self) -> None:
    payee = {"type": "bank_account", "clearing": "6000", "account": "123456789"}
    xml = gen([bg_payment(payee=payee, reference={"type": "invoice_number", "value": "F1"})], SWEDBANK)
    assert "<MmbId>6000</MmbId>" in xml
    assert "<Id>123456789</Id>" in block(xml, "CdtrAcct")
    assert "<SchmeNm><Cd>BBAN</Cd></SchmeNm>" in block(xml, "CdtrAcct")

  @pytest.mark.parametrize(
    ("clearing", "account", "member_id", "bban"),
    [
      # Validex's own account example, 8901-1 914 616 842-3.
      pytest.param("8901-1", "914 616 842-3", "89011", "890119146168423", id="a 5-digit clearing"),
      # Stored without its fifth digit: the mod 10 check digit of 8901 is 1.
      pytest.param("8901", "914 616 842-3", "89011", "890119146168423", id="a 4-digit clearing (check digit derived)"),
      # Swedbank's ISO 2.0 salary example: zero fill up to 15 digits.
      pytest.param("8911-2", "4245210", "89112", "891120004245210", id="a short account (zero filled)"),
    ],
  )
  def test_states_an_8xxxx_clearing_as_8cccc_and_a_15_digit_bban(self, clearing: str, account: str, member_id: str, bban: str) -> None:
    payee = {"type": "bank_account", "clearing": clearing, "account": account}
    xml = gen([bg_payment(payee=payee, reference={"type": "invoice_number", "value": "F1"})], SWEDBANK)
    assert f"<MmbId>{member_id}</MmbId>" in xml
    assert f"<Id>{bban}</Id>" in block(xml, "CdtrAcct")
    assert len(bban) == 15

  def test_sends_an_ocr_to_a_bank_account_as_the_message(self) -> None:
    rmt_inf = block(gen([bg_payment(payee=BANK_ACCOUNT_PAYEE)], SWEDBANK), "RmtInf")
    assert "<Ustrd>12345678</Ustrd>" in rmt_inf
    assert "<Strd>" not in rmt_inf

  @pytest.mark.parametrize("overrides", [pytest.param({}, id="bankgiro"), pytest.param({"payee": PLUSGIRO_PAYEE}, id="plusgiro")])
  def test_states_an_ocr_to_a_giro_payee_as_scor_without_rfrddocamt(self, overrides: dict[str, Any]) -> None:
    doc = parse(gen([bg_payment(**overrides)], SWEDBANK))
    strd = find(doc, "Strd")
    assert shape(strd) == "Strd(CdtrRefInf(Tp(CdOrPrtry(Cd)),Ref))"
    assert texts(strd, "Ref") == ["12345678"]
    assert not list(doc.iter("RfrdDocAmt"))

  def test_drops_the_apostrophe_only_in_the_swedbank_form(self) -> None:
    payment = bg_payment(payee_name="Kalle's Bygg & Co", reference={"type": "invoice_number", "value": "Faktura 1'2"})
    xml = gen([payment], SWEDBANK)
    assert "<Nm>Kalles Bygg + Co</Nm>" in xml
    assert "<Ustrd>Faktura 12</Ustrd>" in xml
    assert "&apos;" not in xml
    # Every other form keeps it (MIG 1.0 allows the apostrophe).
    assert "<Nm>Kalle&apos;s Bygg + Co</Nm>" in gen([payment])

  def test_writes_the_whole_file_in_schema_order(self) -> None:
    doc = parse(gen([bg_payment(payee_city="Veddige")], SWEDBANK))
    assert shape(find(doc, "GrpHdr")) == f"GrpHdr(MsgId,CreDtTm,NbOfTxs,CtrlSum,InitgPty(Nm,{BANK_ID}))"
    assert names(find(doc, "PmtInf")) == [
      "PmtInfId",
      "PmtMtd",
      "BtchBookg",
      "NbOfTxs",
      "CtrlSum",
      "PmtTpInf",
      "ReqdExctnDt",
      "Dbtr",
      "DbtrAcct",
      "DbtrAgt",
      "CdtTrfTxInf",
    ]
    assert shape(find(doc, "CdtTrfTxInf")) == (
      "CdtTrfTxInf(PmtId(InstrId,EndToEndId),Amt(InstdAmt),"
      + "CdtrAgt(FinInstnId(ClrSysMmbId(ClrSysId(Cd),MmbId))),"
      + "Cdtr(Nm,PstlAdr(TwnNm,Ctry)),"
      + "CdtrAcct(Id(Othr(Id,SchmeNm(Prtry)))),"
      + "RmtInf(Strd(CdtrRefInf(Tp(CdOrPrtry(Cd)),Ref))))"
    )

  def test_renders_a_batch_created_before_the_ids_byte_for_byte_as_before(self) -> None:
    pre_fix = {k: v for k, v in SWEDBANK.items() if k != "swedbank"}
    payments = [
      bg_payment(payee_name="Derome Bygg & Industri's AB", payee_city="Veddige"),
      bg_payment(payee=PLUSGIRO_PAYEE, payee_name="Plus AB", amount=200, reference={"type": "invoice_number", "value": "F-1001"}),
    ]
    xml = gen(payments, pre_fix)
    # Accounted's SHA-256 of the file generated before the ISO 2.0 form existed (org number ids, BGNR debit, RfrdDocAmt,
    # apostrophe kept).
    assert hashlib.sha256(xml.encode()).hexdigest() == "c2907cf39de5da51aea63d5e3c8b7c92826be8d99aebafda62f8de21b38ed533"
    assert gen(payments, {**pre_fix, "swedbank": None}) == xml


NORDEA: dict[str, Any] = {
  "name": "Testbolaget AB",
  "org_number": "556677-8899",
  "iban": "SE4530000000031234567890",
  "bic": "NDEASESS",
  "bankgiro": "9912346",
  "city": "Uppsala",
}
SIGNER_ID = "NB10000123456"


class TestNordeaSignerId:
  """Nordea's MIG: InitgPty/Id/OrgId/Othr/Id is the Signer ID agreed with Nordea, SchmeNm/Cd CUST. Its upload refused a file
  naming the org number there ("fel Signer ID", crm#1530)."""

  def test_states_the_signer_id_with_scheme_cust_never_the_org_number(self) -> None:
    # The refused file: one supplier payment of 146.00 from a Nordea account.
    xml = gen([bg_payment(amount=146)], {**NORDEA, "nordea_signer_id": SIGNER_ID})
    initg_pty = block(xml, "InitgPty")
    assert "<Id>NB10000123456</Id>" in initg_pty
    assert "<SchmeNm><Cd>CUST</Cd></SchmeNm>" in initg_pty
    assert "5566778899" not in initg_pty
    assert shape(find(parse(xml), "InitgPty")) == f"InitgPty(Nm,{BANK_ID})"

  def test_the_signer_id_alone_changes_nothing_but_initgpty(self) -> None:
    with_id = gen(mixed_batch(), {**NORDEA, "nordea_signer_id": SIGNER_ID})
    without = gen(mixed_batch(), NORDEA)

    def strip(xml: str) -> str:
      return re.sub(r"<InitgPty>[\s\S]*?</InitgPty>", "", xml)

    assert with_id != without
    assert strip(with_id) == strip(without)
    assert "<Othr><Id>5566778899</Id></Othr>" in block(with_id, "Dbtr")
    assert "<SvcLvl>" not in with_id

  def test_renders_a_batch_created_before_the_signer_id_with_the_org_number(self) -> None:
    for debtor in (NORDEA, {**NORDEA, "nordea_signer_id": None}):
      initg_pty = block(gen([bg_payment()], debtor), "InitgPty")
      assert "<Othr><Id>5566778899</Id></Othr>" in initg_pty
      assert "SchmeNm" not in initg_pty

  def test_leaves_a_swedbank_debtor_on_its_own_signer_id_even_with_a_stray_nordea_id(self) -> None:
    debtor = {**NORDEA, "bic": "SWEDSESS", "swedbank": SWEDBANK["swedbank"], "nordea_signer_id": SIGNER_ID, "nordea_agreement_id": "NB123456"}
    xml = gen([bg_payment()], debtor)
    assert "<Id>260637712ORI0003</Id>" in block(xml, "InitgPty")
    assert "<SchmeNm><Cd>BANK</Cd></SchmeNm>" in block(xml, "InitgPty")
    assert "<Id>260637712CPO0001</Id>" in block(xml, "Dbtr")
    assert "NB123456" not in xml


class TestNordeaAgreementId:
  """Nordea's MIG, Dbtr/Id/OrgId/Othr/Id: "Customer agreement (Nordea's CCM agreement) identification with Nordea is mandatory
  (BANK)"; its Sweden examples add PmtTpInf NURG + SUPP and Dbtr PstlAdr Ctry SE. A file naming the org number there passed the
  upload and was rejected for the missing agreement id (crm#1530)."""

  # A PlusGiro account at Nordea, as in the rejected file.
  DEBTOR = {
    **NORDEA,
    "iban": "SE2895000099602600000000",
    "bankgiro": None,
    "city": "Stockholm",
    "nordea_signer_id": SIGNER_ID,
    "nordea_agreement_id": "NB123456",
  }

  def test_states_the_agreement_id_with_scheme_bank_never_the_org_number(self) -> None:
    xml = gen([bg_payment(amount=934), bg_payment(amount=798), bg_payment(amount=2718)], self.DEBTOR)
    dbtr = block(xml, "Dbtr")
    assert "<Id>NB123456</Id>" in dbtr
    assert "<SchmeNm><Cd>BANK</Cd></SchmeNm>" in dbtr
    assert "5566778899" not in dbtr
    assert "<Id>NB10000123456</Id>" in block(xml, "InitgPty")
    doc = parse(xml)
    assert shape(find(doc, "Dbtr")) == f"Dbtr(Nm,PstlAdr(TwnNm,Ctry),{BANK_ID})"
    assert shape(find(doc, "PmtTpInf")) == "PmtTpInf(SvcLvl(Cd),CtgyPurp(Cd))"
    assert "<SvcLvl><Cd>NURG</Cd></SvcLvl>" in block(xml, "PmtTpInf")
    assert "<CtgyPurp><Cd>SUPP</Cd></CtgyPurp>" in block(xml, "PmtTpInf")

  def test_names_the_debtors_country_even_without_a_town(self) -> None:
    dbtr = block(gen([bg_payment()], {**self.DEBTOR, "city": None}), "Dbtr")
    assert "<PstlAdr>" in dbtr
    assert "<Ctry>SE</Ctry>" in dbtr
    assert "<TwnNm>" not in dbtr

  def test_keeps_every_other_part_of_the_file(self) -> None:
    def strip(xml: str) -> str:
      return re.sub(r"\s*<PmtTpInf>[\s\S]*?</PmtTpInf>", "", re.sub(r"\s*<Dbtr>[\s\S]*?</Dbtr>", "", xml))

    with_agreement = gen(mixed_batch(), self.DEBTOR)
    signer_only = gen(mixed_batch(), {**self.DEBTOR, "nordea_agreement_id": None})
    assert with_agreement != signer_only
    assert strip(with_agreement) == strip(signer_only)
