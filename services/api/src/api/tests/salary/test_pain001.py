"""Port of src/lib/salary/__tests__/pain001.test.ts (36 cases): the salary pain.001.001.03 generator. Its bytes are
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


def block(out: str, tag: str) -> str:
  """The first <tag>...</tag> block of the file."""
  return blocks(out, tag)[0]


def blocks(out: str, tag: str) -> list[str]:
  """Every <tag>...</tag> block of the file, in order."""
  found = re.findall(rf"<{tag}>.*?</{tag}>", out, flags=re.DOTALL)
  assert found, tag
  return found


class TestGeneratePain001ForASwedbankDebtor:
  """Swedbank's file service validates uploads against its MIG 2.0 (crm#1117): the shapes below follow Swedbank's own
  "Salaries example.xml"."""

  COMPANY: Any = {
    "name": "Kalle's Bygg AB",
    "orgNumber": "556123-4567",
    "iban": "SE4580000832790000012345",
    "bic": "SWEDSESS",
    "city": "Uppsala",
    "swedbank": {"signer_id": "260637712ORI0003", "corporate_pay_id": "260637712CPO0001"},
  }
  EMPLOYEES = [
    {"name": "Anna Andersson", "clearingNumber": "5678", "bankAccountNumber": "1234567890", "netSalary": 28000, "city": "Arboga"},
    {"name": "Karl Karlsson", "clearingNumber": "8911-2", "bankAccountNumber": "4245210", "netSalary": 35550, "city": None},
  ]
  # Payday Monday 27 April 2026.
  OPTIONS: Any = {"messageId": "ACCOUNTED-5561234567-2026-04", "paymentDate": "2026-04-27", "periodLabel": "2026-04"}

  def xml(self, company: dict[str, Any] | None = None, employees: list[dict[str, Any]] | None = None, options: dict[str, Any] | None = None) -> str:
    return xml({**self.COMPANY, **(company or {})}, employees or self.EMPLOYEES, {**self.OPTIONS, **(options or {})})

  def test_identifies_the_sender_by_the_signerid_with_schmenm_bank_never_the_org_number(self) -> None:
    out = self.xml()
    assert "<Othr><Id>260637712ORI0003</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in block(out, "InitgPty")
    assert "5561234567</Id>" not in out

  def test_identifies_the_agreement_by_the_corporate_pay_id_after_a_postal_address_in_dbtr(self) -> None:
    dbtr = block(self.xml(), "Dbtr")
    assert "<TwnNm>Uppsala</TwnNm>" in dbtr
    assert "<Ctry>SE</Ctry>" in dbtr
    assert "<Othr><Id>260637712CPO0001</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in dbtr
    # XSD order: Nm, PstlAdr, Id.
    assert dbtr.index("<Nm>") < dbtr.index("<PstlAdr>") < dbtr.index("<Id>")

  def test_writes_a_country_only_debtor_address_when_the_company_town_is_unknown(self) -> None:
    dbtr = block(self.xml({"city": None}), "Dbtr")
    assert "<PstlAdr>" in dbtr
    assert "<TwnNm>" not in dbtr
    assert "<Ctry>SE</Ctry>" in dbtr

  def test_states_service_level_nurg_before_category_purpose_sala(self) -> None:
    pmt_tp_inf = block(self.xml(), "PmtTpInf")
    assert pmt_tp_inf.index("<SvcLvl><Cd>NURG</Cd></SvcLvl>") < pmt_tp_inf.index("<CtgyPurp><Cd>SALA</Cd></CtgyPurp>")

  def test_asks_for_the_banking_day_before_payday_the_day_swedbank_debits(self) -> None:
    # Monday payday: Swedbank debits on Friday and the salary arrives Monday.
    assert "<ReqdExctnDt>2026-04-24</ReqdExctnDt>" in self.xml()
    # Tuesday after Easter: annandag påsk, the weekend and långfredagen are skipped.
    assert "<ReqdExctnDt>2026-04-02</ReqdExctnDt>" in self.xml(options={"paymentDate": "2026-04-07"})

  def test_names_swedbank_by_swedsess_with_country_se_as_the_debtor_agent(self) -> None:
    out = self.xml({"bic": "swedsessxxx"})
    dbtr_agt = block(out, "DbtrAgt")
    assert "<BIC>SWEDSESS</BIC>" in dbtr_agt
    assert "<PstlAdr><Ctry>SE</Ctry></PstlAdr>" in dbtr_agt
    assert "swedsessxxx" not in out

  def test_writes_an_8xxxx_clearing_as_mmbid_8cccc_and_a_15_digit_bban_a_4_digit_clearing_separately(self) -> None:
    txs = blocks(self.xml(), "CdtTrfTxInf")
    assert len(txs) == 2
    assert "<MmbId>5678</MmbId>" in txs[0]
    assert "<Id>1234567890</Id>" in txs[0]
    # Swedbank's own example: clearing 8911-2, account 424 521-0.
    assert "<MmbId>89112</MmbId>" in txs[1]
    assert "<Id>891120004245210</Id>" in txs[1]

  def test_derives_the_fifth_digit_of_an_8xxx_clearing_stored_with_four(self) -> None:
    sara = {"name": "Sara Svensson", "clearingNumber": "8901", "bankAccountNumber": "9146168423", "netSalary": 30000}
    tx = block(self.xml(employees=[sara]), "CdtTrfTxInf")
    # Swedbank's Validex example: 8901-1, 914 616 842-3.
    assert "<MmbId>89011</MmbId>" in tx
    assert "<Id>890119146168423</Id>" in tx

  def test_gives_every_employee_a_postal_address_with_the_town_when_known(self) -> None:
    anna, karl = blocks(self.xml(), "Cdtr")
    assert "<TwnNm>Arboga</TwnNm>" in anna
    assert "<Ctry>SE</Ctry>" in anna
    assert anna.index("<Nm>") < anna.index("<PstlAdr>")
    assert "<TwnNm>" not in karl
    assert "<Ctry>SE</Ctry>" in karl

  def test_keeps_names_to_the_mig_2_0_character_set_which_has_no_apostrophe(self) -> None:
    out = self.xml()
    assert "<Nm>Kalles Bygg AB</Nm>" in block(out, "InitgPty")
    assert "<Nm>Kalles Bygg AB</Nm>" in block(out, "Dbtr")
    assert "&apos;" not in out

  def test_carries_no_remittance_information_and_no_purpose_code(self) -> None:
    out = self.xml()
    assert "<RmtInf>" not in out
    assert "<Purp>" not in out

  def test_keeps_the_pmtinf_elements_in_xsd_order(self) -> None:
    pmt_inf = block(self.xml(), "PmtInf")
    positions = [pmt_inf.index(tag) for tag in ("<PmtTpInf>", "<ReqdExctnDt>", "<Dbtr>", "<DbtrAcct>", "<DbtrAgt>", "<CdtTrfTxInf>")]
    assert positions == sorted(positions)


class TestGeneratePain001ForEveryOtherBank:
  def test_ignores_town_and_swedbank_fields_without_swedbank_ids_the_file_is_unchanged(self) -> None:
    company: Any = {"name": "Kalle's Bygg AB", "orgNumber": "556123-4567", "iban": "SE1234567890123456789012", "bic": "ESSESESS"}
    employees = [
      {"name": "Anna Andersson", "clearingNumber": "5678", "bankAccountNumber": "1234567890", "netSalary": 28000},
      {"name": "Sara Svensson", "clearingNumber": "83279", "bankAccountNumber": "1234567890", "netSalary": 30000},
    ]
    options: Any = {"messageId": "ACCOUNTED-5561234567-2026-04", "paymentDate": "2026-04-27", "periodLabel": "2026-04"}

    def frozen() -> str:
      return "2026-04-20T08:00:00Z"

    plain = generate_pain001(company, employees, options, now=frozen)
    with_extras = generate_pain001({**company, "city": "Uppsala", "swedbank": None}, [{**e, "city": "Arboga"} for e in employees], options, now=frozen)

    assert with_extras == plain
    assert "<ReqdExctnDt>2026-04-27</ReqdExctnDt>" in plain
    assert "<PstlAdr>" not in plain
    assert "<SvcLvl>" not in plain
    assert "<Nm>Kalle&apos;s Bygg AB</Nm>" in plain


def routing(out: str) -> list[tuple[str, str]]:
  pairs = []
  for tx in blocks(out, "CdtTrfTxInf"):
    member = re.search(r"<MmbId>([^<]+)</MmbId>", tx)
    account = re.search(r"<CdtrAcct>\s*<Id>\s*<Othr>\s*<Id>([^<]+)</Id>\s*<SchmeNm><Cd>BBAN</Cd></SchmeNm>", tx)
    assert member is not None
    assert account is not None
    pairs.append((member.group(1), account.group(1)))
  return pairs


class TestGeneratePain001ForADanskeBankOrNordeaDebtor:
  """crm#1218: Danske Bank reads the employee account from CdtrAcct alone (MIG v3.6, 2.80; Appendix C: no ClrSysMmbId
  for Sweden) and took a 7-digit account without its clearing for a plusgiro number. Nordea wants the clearing in the
  BBAN too (Appendix Sweden 2026-10-08, s. 2.3.5). Invented accounts throughout."""

  COMPANY: Any = {"name": "Test AB", "orgNumber": "556123-4567", "iban": "SE7212000000012200111878"}
  EMPLOYEES = [
    {"name": "Anna Andersson", "clearingNumber": "1344", "bankAccountNumber": "2045678", "netSalary": 28000},
    {"name": "Bo Berg", "clearingNumber": "83279", "bankAccountNumber": "1234567890", "netSalary": 30000},
    {"name": "Cia Ceder", "clearingNumber": "6000", "bankAccountNumber": "123456789", "netSalary": 31000},
    {"name": "Dan Dahl", "clearingNumber": "3300", "bankAccountNumber": "8001011234", "netSalary": 32000},
  ]
  OPTIONS: Any = {"messageId": "ACCOUNTED-5561234567-2026-10", "paymentDate": "2026-10-23", "periodLabel": "2026-10"}

  @pytest.mark.parametrize("bic", ["DABASESX", "NDEASESS"])
  def test_cdtracct_carries_clearing_and_account_cdtragt_keeps_the_clearing(self, bic: str) -> None:
    assert routing(xml({**self.COMPANY, "bic": bic}, self.EMPLOYEES, self.OPTIONS)) == [
      ("1344", "13442045678"),
      ("8327", "832791234567890"),
      ("6000", "6000123456789"),
      ("3300", "33008001011234"),
    ]

  def test_an_employee_account_typed_with_its_clearing_in_front_reaches_the_same_bban(self) -> None:
    typed_in_full = [{**self.EMPLOYEES[0], "bankAccountNumber": "13442045678"}]
    assert routing(xml({**self.COMPANY, "bic": "DABASESX"}, typed_in_full, self.OPTIONS)) == [("1344", "13442045678")]

  def test_every_other_bank_keeps_the_account_without_the_clearing_the_file_is_unchanged(self) -> None:
    company = {**self.COMPANY, "iban": "SE3550000000054910000003", "bic": "ESSESESS"}
    assert routing(xml(company, self.EMPLOYEES, self.OPTIONS)) == [
      ("1344", "2045678"),
      ("8327", "91234567890"),
      ("6000", "123456789"),
      ("3300", "8001011234"),
    ]
    assert routing(xml({**company, "bic": "HANDSESS"}, self.EMPLOYEES, self.OPTIONS))[0] == ("1344", "2045678")


class TestGeneratePain001ForANordeaDebtorWithItsSignerId:
  """Nordea checks InitgPty against the file agreement: the Signer ID with SchmeNm CUST, never the org number
  (crm#1530)."""

  COMPANY: Any = {"name": "Test AB", "orgNumber": "556123-4567", "iban": "SE4530000000031234567890", "bic": "NDEASESS"}
  EMPLOYEES = [{"name": "Anna Andersson", "clearingNumber": "1344", "bankAccountNumber": "2045678", "netSalary": 28000}]
  OPTIONS: Any = {"messageId": "ACCOUNTED-5561234567-2026-10", "paymentDate": "2026-10-23", "periodLabel": "2026-10"}
  SENDER = "<Othr><Id>NB10000123456</Id><SchmeNm><Cd>CUST</Cd></SchmeNm></Othr>"

  def xml(self, **ids: str) -> str:
    return xml({**self.COMPANY, **ids}, self.EMPLOYEES, self.OPTIONS)

  def test_with_the_signer_id_alone_identifies_the_sender_by_it_the_debtor_keeps_the_org_number(self) -> None:
    out = self.xml(nordea_signer_id="NB10000123456")
    assert self.SENDER in block(out, "InitgPty")
    assert "5561234567" not in block(out, "InitgPty")
    assert "<Othr><Id>5561234567</Id></Othr>" in block(out, "Dbtr")

  def test_without_a_signer_id_keeps_the_org_number_as_before(self) -> None:
    assert "<Othr><Id>5561234567</Id></Othr>" in block(self.xml(), "InitgPty")

  def test_with_the_ccm_agreement_id_names_it_with_schmenm_bank_as_the_debtor_with_country_se_and_svclvl_nurg(self) -> None:
    # Nordea's MIG: the CCM agreement identification is mandatory (BANK) and the debtor's country is required; Example
    # 5.9 (Sweden, salary) writes SvcLvl NURG before CtgyPurp SALA.
    out = self.xml(city="Stockholm", nordea_signer_id="NB10000123456", nordea_agreement_id="NB123456")
    dbtr = block(out, "Dbtr")
    assert "<Othr><Id>NB123456</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in dbtr
    assert "<TwnNm>Stockholm</TwnNm>" in dbtr
    assert "<Ctry>SE</Ctry>" in dbtr
    assert "5561234567" not in dbtr
    assert self.SENDER in block(out, "InitgPty")
    assert re.search(r"<SvcLvl><Cd>NURG</Cd></SvcLvl>\s*<CtgyPurp><Cd>SALA</Cd></CtgyPurp>", block(out, "PmtTpInf"))
    # Payday stays the requested date: only Swedbank's guide moves it.
    assert "<ReqdExctnDt>2026-10-23</ReqdExctnDt>" in out
