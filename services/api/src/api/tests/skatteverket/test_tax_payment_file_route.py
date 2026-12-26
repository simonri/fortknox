"""Ports of src/app/api/skatteverket/tax-payments/[period]/payment-file/__tests__/route.test.ts (28 cases) and
route.paying-account.test.ts (1 case) against the real route, tables, debtor resolution and file generators. What the TS asserted on the
mocked generators' arguments is read back from the file."""

import re
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.skatteverket import tax_payments
from api.skatteverket.skattekonto_ocr import generate_skattekonto_ocr
from api.tests.banking.conftest import insert_bank_connection
from api.tests.banking.ingest_world import failing_statement
from api.tests.salary.conftest import anonymous, as_viewer, insert_cash_account, insert_row, insert_run, refuse, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5566778899"
OCR = generate_skattekonto_ocr(ORG, "aktiebolag")
SEB_IBAN = "SE3550000000054910000003"
SETTINGS = {"vat_registered": True, "vat_taxable_base_over_40m": False, "bankgiro": "123-4566", "city": "Stockholm"}


class TaxFile:
  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.client, self.session, self.user, self.company, self.monkeypatch = client, session, user, company, monkeypatch
    self.today("2026-01-02")

  def today(self, day: str) -> None:
    """A file made after the day before the due day leaves on the first banking day from today, so the tests name the day."""
    self.monkeypatch.setattr(tax_payments, "today_iso_stockholm", lambda: day)

  async def set_company(self, *, org_number: str | None = ORG, settings_org_number: str | None = ORG, entity_type: str = "aktiebolag", **settings: Any) -> None:
    await self.session.execute(
      text("UPDATE companies SET name = 'Test AB', org_number = :o, entity_type = :t WHERE id = :c"), {"o": org_number, "t": entity_type, "c": self.company}
    )
    await self.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": self.company})
    owner = {"user_id": self.user.id, "company_id": self.company, "company_name": "Test AB", "org_number": settings_org_number}
    await insert_row(self.session, "company_settings", {**owner, **SETTINGS, **settings})

  async def agi(self, period: str = "2026-04", **columns: Any) -> UUID:
    year, month = map(int, period.split("-"))
    values = {"total_tax": 1000, "total_avgifter": 500, "status": "submitted", "xml_content": "<x/>", "individuppgifter": "[]", **columns}
    return await insert_row(
      self.session, "agi_declarations", {"company_id": self.company, "user_id": self.user.id, "period_year": year, "period_month": month, **values}
    )

  async def bank(self, iban: str | None = SEB_IBAN, **columns: Any) -> None:
    await self.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": self.company})
    await insert_cash_account(self.session, self.company, name="Företagskonto", iban=iban, **columns)

  async def get(self, period: str = "2026-04", **params: str) -> httpx.Response:
    return await self.client.get(f"/skatteverket/tax-payments/{period}/payment-file", params=params)

  async def lb(self, period: str = "2026-04") -> str:
    """The LB file's payment record (TK14)."""
    res = await self.get(period)
    assert res.status_code == 200, res.text
    records = res.content.decode("latin-1").split("\r\n")
    assert [record[:2] for record in records] == ["11", "14", "29", ""]
    return records[1]

  async def xml(self, period: str = "2026-04") -> str:
    res = await self.get(period, format="pain001")
    assert res.status_code == 200, res.text
    return res.text

  async def stamps(self, period_month: int = 4) -> tuple[Any, Any]:
    sql = "SELECT tax_payment_file_generated_at, tax_payment_file_format FROM agi_declarations WHERE company_id = :c AND period_month = :m"
    found = (await self.session.execute(text(sql), {"c": self.company, "m": period_month})).one()
    return found[0], found[1]


def lb_ocr(record: str) -> str:
  return record[12:37].strip()


def lb_amount_ore(record: str) -> int:
  return int(record[37:49])


def lb_day(record: str) -> str:
  return record[49:55]


def debtor_accounts(xml: str) -> list[str]:
  return re.findall(r"<DbtrAcct>.*?</DbtrAcct>", xml, re.S)


@pytest_asyncio.fixture
async def tax(client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> TaxFile:
  world = TaxFile(client, session, user, await make_company(session, user), monkeypatch)
  await world.set_company()
  await world.bank()
  return world


class TestDoors:
  async def test_401_when_not_authenticated(self, app: FastAPI, tax: TaxFile) -> None:
    assert (await anonymous(app, "GET", "/skatteverket/tax-payments/2026-04/payment-file")).status_code == 401

  async def test_403_for_a_viewer_without_write_permission(self, tax: TaxFile) -> None:
    agi = await tax.agi()
    await as_viewer(tax.session, tax.company, tax.user)
    assert (await tax.get()).status_code == 403
    assert (await row(tax.session, "agi_declarations", agi))["tax_payment_file_generated_at"] is None

  @pytest.mark.parametrize("period", ["2026-4", "nope", "2026-04-01"])
  async def test_400_for_an_invalid_period(self, tax: TaxFile, period: str) -> None:
    res = await tax.get(period)
    assert (res.status_code, res.json()) == (400, {"error": "Ogiltig period. Använd YYYY-MM (t.ex. 2026-04)."})

  @pytest.mark.parametrize("unknown", ["csv", ""])
  async def test_400_for_an_unknown_format(self, tax: TaxFile, unknown: str) -> None:
    await tax.agi()
    res = await tax.get(format=unknown)
    assert (res.status_code, res.json()) == (400, {"error": "Ogiltigt filformat. Använd bg_lb eller pain001."})
    assert await tax.stamps() == (None, None)

  async def test_404_when_the_period_has_no_agi(self, tax: TaxFile) -> None:
    await tax.agi("2026-05")
    res = await tax.get()
    assert (res.status_code, res.json()) == (404, {"error": "Ingen AGI för perioden 2026-04. Generera AGI först."})

  async def test_400_when_there_is_nothing_to_pay(self, tax: TaxFile) -> None:
    await tax.agi(total_tax=0, total_avgifter=0)
    res = await tax.get()
    assert (res.status_code, res.json()) == (400, {"error": "Inget belopp att betala för perioden 2026-04."})

  async def test_a_month_that_does_not_exist_has_no_agi(self, tax: TaxFile) -> None:
    assert (await tax.get("2026-13")).status_code == 404


class TestBgLb:
  async def test_generates_the_lb_file(self, tax: TaxFile) -> None:
    agi = await tax.agi()
    res = await tax.get()
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "text/plain; charset=iso-8859-1"
    assert "bg_lb_skatt_2026-04.txt" in res.headers["Content-Disposition"]
    record = res.content.decode("latin-1").split("\r\n")[1]
    assert record[2:12] == "0050501055"
    assert (lb_ocr(record), lb_amount_ore(record)) == (OCR, 150000)
    assert record[60:80].strip() == "Skatteverket"
    stamped = await row(tax.session, "agi_declarations", agi)
    assert stamped["tax_payment_file_generated_at"] is not None
    assert stamped["tax_payment_file_format"] == "bg_lb"

  # The money leaves the banking day before the period's due day, the day Betala via banken picks.
  @pytest.mark.parametrize(
    ("period", "over_40m", "expected"),
    [
      ("2026-04", False, "260511"),  # due Tuesday 12 May
      ("2026-11", False, "261211"),  # due Monday 14 December: the 12th is a Saturday
      ("2026-12", False, "270115"),  # due Monday 18 January: the 17th is a Sunday
      ("2026-07", False, "260814"),  # due Monday 17 August
      ("2026-07", True, "260811"),  # above 40 MSEK August is due the 12th
    ],
  )
  async def test_dates_the_payment_the_banking_day_before_the_due_day(self, tax: TaxFile, period: str, over_40m: bool, expected: str) -> None:
    await tax.set_company(vat_taxable_base_over_40m=over_40m)
    await tax.agi(period)
    assert lb_day(await tax.lb(period)) == expected

  async def test_a_file_made_after_that_day_leaves_on_the_first_banking_day_from_today(self, tax: TaxFile) -> None:
    # April's tax was due 12 May; the file is made on Saturday 16 May.
    tax.today("2026-05-16")
    await tax.agi()
    assert lb_day(await tax.lb()) == "260518"

  async def test_a_file_made_on_that_day_leaves_the_same_day(self, tax: TaxFile) -> None:
    tax.today("2026-05-11")
    await tax.agi()
    assert lb_day(await tax.lb()) == "260511"

  async def test_makes_no_file_when_the_settings_that_decide_the_due_day_cannot_be_read(self, tax: TaxFile) -> None:
    # Read as "a small company", a failed read would date a 40 MSEK company's August payment five days late.
    await tax.agi("2026-07")
    async with failing_statement(tax.session, "vat_taxable_base_over_40m"), tax.session.begin_nested() as savepoint:
      res = await tax.get("2026-07")
      await savepoint.rollback()
    assert res.status_code >= 500
    assert await tax.stamps(7) == (None, None)

  async def test_reads_a_number_held_in_settings_alone(self, tax: TaxFile) -> None:
    await tax.set_company(org_number="")
    await tax.agi()
    assert lb_ocr(await tax.lb()) == OCR

  async def test_400_when_neither_stored_copy_holds_a_number(self, tax: TaxFile) -> None:
    await tax.set_company(org_number=None, settings_org_number=None)
    await tax.agi()
    res = await tax.get()
    assert (res.status_code, res.json()) == (400, {"error": "Organisationsnummer saknas för företaget."})

  async def test_pays_the_declared_whole_krona_totals_as_they_are(self, tax: TaxFile) -> None:
    await tax.agi(total_tax=12268, total_avgifter=16073)
    assert lb_amount_ore(await tax.lb()) == 2834100

  async def test_keeps_paying_ore_exact_for_legacy_ore_bearing_declarations(self, tax: TaxFile) -> None:
    # Legacy rows predate the whole-krona storage: their salary bookings credited 2731 with the öre, so the payment keeps clearing 2731 in full.
    await tax.agi(total_tax=12268, total_avgifter=16073.84)
    assert lb_amount_ore(await tax.lb()) == 2834184

  async def test_asks_for_the_ocr_under_the_legal_form(self, tax: TaxFile) -> None:
    """A sole trader is not 16 + the number."""
    await tax.set_company(org_number="8003740118", settings_org_number="8003740118", entity_type="enskild_firma")
    await tax.agi()
    ocr = lb_ocr(await tax.lb())
    assert ocr == generate_skattekonto_ocr("8003740118", "enskild_firma")
    assert ocr.startswith("198003740118")

  async def test_answers_a_number_that_fits_no_filing_with_the_way_out(self, tax: TaxFile) -> None:
    await tax.set_company(org_number="198003740118", settings_org_number="198003740118")
    await tax.agi()
    res = await tax.get()
    assert res.status_code == 400
    assert "kontakta supporten" in res.json()["error"]
    assert await tax.stamps() == (None, None)

  @pytest.mark.parametrize(
    ("bankgiro", "message"),
    [
      (None, "Företagets bankgironummer är inte ifyllt. Fyll i det under Inställningar → Fakturor för att skapa betalfilen."),
      ("123-4567", "Bankgironumret är ogiltigt (felaktig kontrollsiffra)."),
    ],
  )
  async def test_400_without_a_usable_bankgiro(self, tax: TaxFile, bankgiro: str | None, message: str) -> None:
    await tax.set_company(bankgiro=bankgiro)
    await tax.agi()
    res = await tax.get()
    assert (res.status_code, res.json()) == (400, {"error": message})
    assert await tax.stamps() == (None, None)

  async def test_hands_the_file_out_when_the_stamp_is_refused(self, tax: TaxFile) -> None:
    await tax.agi()
    await refuse(tax.session, "agi_declarations", when="BEFORE UPDATE")
    assert lb_amount_ore(await tax.lb()) == 150000
    assert await tax.stamps() == (None, None)


class TestPain001:
  async def test_keeps_the_message_id_a_12_digit_company_row_has_always_given(self, tax: TaxFile) -> None:
    """A re-download stays one message."""
    await tax.set_company(org_number="165566778899")
    await tax.agi()
    assert "<MsgId>SKATT-2026-04-165566778899</MsgId>" in await tax.xml()

  async def test_generates_a_pain001_file(self, tax: TaxFile) -> None:
    await tax.agi()
    res = await tax.get(format="pain001")
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "application/xml; charset=utf-8"
    assert "pain001_skatt_2026-04.xml" in res.headers["Content-Disposition"]
    assert "<NbOfTxs>1</NbOfTxs>" in res.text
    assert "<ReqdExctnDt>2026-05-11</ReqdExctnDt>" in res.text
    creditor = re.findall(r"<CdtrAcct>.*?</CdtrAcct>", res.text, re.S)
    assert len(creditor) == 1
    assert "<Id>50501055</Id>" in creditor[0]
    assert re.search(r"<Cdtr>\s*<Nm>Skatteverket</Nm>", res.text)
    assert "<TwnNm>Solna</TwnNm>" in res.text
    assert '<InstdAmt Ccy="SEK">1500.00</InstdAmt>' in res.text
    assert f"<Ref>{OCR}</Ref>" in res.text
    generated_at, file_format = await tax.stamps()
    assert generated_at is not None
    assert file_format == "pain001"

  async def test_debits_the_iban_when_the_company_banks_with_danske_bank(self, tax: TaxFile) -> None:
    await tax.bank("SE7212000000012200111878")
    await tax.agi()
    xml = await tax.xml()
    debtor = debtor_accounts(xml)
    assert len(debtor) == 1
    assert "<IBAN>SE7212000000012200111878</IBAN>" in debtor[0]
    assert "BGNR" not in debtor[0]
    assert "<BIC>DABASESX</BIC>" in xml
    # Still a payment to Skatteverket's bankgiro with the skattekonto OCR.
    creditor = re.findall(r"<CdtrAcct>.*?</CdtrAcct>", xml, re.S)[0]
    assert "<Id>50501055</Id>" in creditor
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in creditor
    assert f"<Ref>{OCR}</Ref>" in xml
    assert '<InstdAmt Ccy="SEK">1500.00</InstdAmt>' in xml

  async def test_keeps_debiting_the_company_bankgiro_at_every_other_bank(self, tax: TaxFile) -> None:
    await tax.agi()
    xml = await tax.xml()
    debtor = debtor_accounts(xml)
    assert len(debtor) == 1
    assert "<Id>1234566</Id>" in debtor[0]
    assert "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>" in debtor[0]
    assert "<BIC>ESSESESS</BIC>" in xml

  @pytest.mark.parametrize(
    "ids", [{"swedbank_signer_id": "123456789ORI0001", "swedbank_corporate_pay_id": "123456789CPO0001"}, {}], ids=["with its Swedbank ids", "without them"]
  )
  async def test_400_for_a_swedbank_company(self, tax: TaxFile, ids: dict[str, str]) -> None:
    """ISO 2.0 does not pay to a bankgiro (crm#1156)."""
    await tax.set_company(**ids)
    await tax.bank("SE3580000832790000012345")
    await tax.agi()
    res = await tax.get(format="pain001")
    assert (res.status_code, res.json()["error"]) == (
      400,
      "Swedbanks ISO 2.0-avtal betalar bara till bankkonton, och Skatteverket tar bara emot betalningar på bankgiro. Betala skatten i internetbanken.",
    )
    assert await tax.stamps() == (None, None)

  @pytest.mark.parametrize(
    ("ids", "asked"),
    [({}, "Nordea kräver företagets Signer ID"), ({"nordea_signer_id": "NB10000123456"}, "Nordea kräver företagets avtals-ID")],
    ids=["no Signer ID", "only the Signer ID"],
  )
  async def test_400_asking_a_nordea_company_for_the_id_it_lacks(self, tax: TaxFile, ids: dict[str, str], asked: str) -> None:
    """crm#1530."""
    await tax.set_company(**ids)
    await tax.bank("SE4530000000031234567890")
    await tax.agi()
    res = await tax.get(format="pain001")
    assert res.status_code == 400
    assert asked in res.json()["error"]
    assert "Inställningar → Fakturor" in res.json()["error"]

  async def test_names_a_nordea_companys_signer_id_as_the_sender_and_its_agreement_id_as_the_debtor(self, tax: TaxFile) -> None:
    await tax.set_company(nordea_signer_id="NB10000123456", nordea_agreement_id="NB123456")
    await tax.bank("SE4530000000031234567890")
    await tax.agi()
    xml = await tax.xml()
    assert "<BIC>NDEASESS</BIC>" in xml
    assert "<Id>NB10000123456</Id>" in re.findall(r"<InitgPty>.*?</InitgPty>", xml, re.S)[0]
    assert "<Id>NB123456</Id>" in re.findall(r"<Dbtr>.*?</Dbtr>", xml, re.S)[0]

  async def test_keeps_the_period_in_every_id_so_two_months_never_share_an_end_to_end_id(self, tax: TaxFile) -> None:
    ids = []
    for period in ("2026-04", "2026-05"):
      await tax.agi(period)
      xml = await tax.xml(period)
      assert f"<MsgId>SKATT-{period}-5566778899</MsgId>" in xml
      ids += re.findall(r"<EndToEndId>(.*?)</EndToEndId>", xml)
    assert len(ids) == 2
    assert "2026-04" in ids[0]
    assert "2026-05" in ids[1]

  async def test_400_when_the_debtor_is_missing_an_iban(self, tax: TaxFile, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_account(*_: Any) -> dict[str, Any]:
      return {"ok": False, "missing": "iban"}

    monkeypatch.setattr(tax_payments, "resolve_batch_debtor", no_account)
    await tax.agi()
    res = await tax.get(format="pain001")
    assert res.status_code == 400
    assert res.json()["error"] == "Företagets IBAN saknas. Fyll i det under Inställningar → Fakturor för att skapa betalfil (ISO 20022)."

  async def test_400_naming_the_paying_account_when_it_has_no_iban(self, tax: TaxFile) -> None:
    """crm#1483."""
    await tax.bank(None)
    await tax.agi()
    res = await tax.get(format="pain001")
    assert (res.status_code, res.json()["error"]) == (
      400,
      "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor.",
    )
    assert await tax.stamps() == (None, None)

  async def test_pays_from_the_primary_bank_account_not_the_savings_account_invoices_print(self, tax: TaxFile) -> None:
    """route.paying-account.test.ts (crm#1483): the account the salary verifikat credits, never the IBAN SEK invoices print."""
    iban_1930, iban_1931 = "SE4550000000058398257466", "SE7150000000058391234567"
    # No company bankgiro: the bankgiro payee is then debited from the IBAN.
    await tax.set_company(iban=iban_1931, bic="ESSESESS", bankgiro=None)
    seb = await insert_bank_connection(tax.session, tax.company, tax.user.id, bank_name="SEB", bic="ESSESESS")
    await tax.bank(iban_1930, bank_connection_id=seb)
    savings = {"name": "Sparkonto", "ledger_account": "1931", "is_primary": False, "iban": iban_1931, "payee_iban": iban_1931}
    await insert_cash_account(tax.session, tax.company, bank_connection_id=seb, **savings)
    await tax.agi()
    xml = await tax.xml()
    assert re.findall(r"<DbtrAcct>.*?<IBAN>([^<]+)</IBAN>", xml, re.S) == [iban_1930]
    assert iban_1931 not in xml


class TestADeclarationHoldingOneRunOfItsMonth:
  """crm#1768."""

  async def _own(self, tax: TaxFile) -> UUID:
    return await insert_run(tax.session, tax.company, tax.user.id, period_month=4, payment_date="2026-04-25", status="booked")

  async def _other(self, tax: TaxFile) -> UUID:
    return await insert_run(tax.session, tax.company, tax.user.id, period_month=3, payment_date="2026-04-05", status="booked")

  @pytest.mark.parametrize("file_format", ["bg_lb", "pain001"])
  async def test_refuses_with_409_naming_the_other_run_and_stamps_nothing(self, tax: TaxFile, file_format: str) -> None:
    own, other = await self._own(tax), await self._other(tax)
    await tax.agi(status="generated", salary_run_id=own)
    res = await tax.get(format=file_format)
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "AGI_PAYMENT_PERIOD_CONFLICT"
    assert error["message"] == " ".join(
      [
        "Lönekörningen för 2026-03 med utbetalning 2026-04-05 hör också till redovisningsperiod 2026-04.",
        "Arbetsgivardeklarationen som Fortknox har för 2026-04 räknar bara med en av körningarna, så dess belopp betalas inte från Fortknox.",
        "Lämna in deklarationen för 2026-04 med summan av körningarna i Skatteverkets e-tjänst och betala det belopp den ger.",
      ]
    )
    assert error["message_en"].startswith("The salary run for 2026-03 paid out 2026-04-05 also belongs to reporting period 2026-04.")
    assert error["details"]["period"] == "2026-04"
    assert error["details"]["other_salary_run_id"] == str(other)
    assert await tax.stamps() == (None, None)

  async def test_generates_the_file_as_before_for_a_single_run_month(self, tax: TaxFile) -> None:
    await tax.agi(status="generated", salary_run_id=await self._own(tax))
    assert lb_amount_ore(await tax.lb()) == 150000
    assert (await tax.stamps())[1] == "bg_lb"

  async def test_generates_the_file_as_before_for_a_filed_declaration(self, tax: TaxFile) -> None:
    own, _ = await self._own(tax), await self._other(tax)
    await tax.agi(status="accepted", salary_run_id=own)
    async with failing_statement(tax.session, "salary_runs"):
      assert lb_amount_ore(await tax.lb()) == 150000

  async def test_refuses_when_the_runs_cannot_be_read_and_stamps_nothing(self, tax: TaxFile) -> None:
    await tax.agi(status="generated", salary_run_id=await self._own(tax))
    async with failing_statement(tax.session, "FROM salary_runs"), tax.session.begin_nested() as savepoint:
      res = await tax.get()
      await savepoint.rollback()
    assert res.status_code >= 500
    assert await tax.stamps() == (None, None)
