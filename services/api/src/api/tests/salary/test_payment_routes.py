"""Ports of src/app/api/salary/runs/[id]/payment/{bank-list,bank-list/pdf,bg-lb,pain001}/__tests__/route.test.ts
(6 + 5 + 7 + 17 cases).

The TS tests queued the builder's reads and, for the downloads, stubbed the generators and the net-payout helper; here
the run, company, settings and employees are rows and the real generators run (their bytes are pinned by
tests/parity/salary). Where a TS case asserted the stubbed generator's arguments, the case reads the file it wrote.

The cases marked needs_stub wait for banking's paying account and file ids; TestDebtorRefusals pins what the routes do
with their answers meanwhile.
"""

from typing import Any
from uuid import UUID

import httpx
import pypdfium2 as pdfium
import pytest
from api.cash_accounts.nordea import NORDEA_AGREEMENT_ID_MISSING_SV, NORDEA_SIGNER_ID_MISSING_SV
from api.models.user import User
from api.salary.payment import build_payment_file
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_row, insert_run, insert_run_employee
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTINGS = {
  "company_name": "Testbolaget AB",
  "iban": "SE4550000000058398257466",
  "bic": "HANDSESS",
  "clearing_number": "6000",
  "bank_name": None,
  "bankgiro": "5050-1055",
  "preferred_payment_format": "pain001",
}


async def set_company(session: AsyncSession, company: UUID, *, org_number: str | None = "556000-0000", **settings: Any) -> None:
  await session.execute(text("UPDATE companies SET name = 'Testbolaget AB', org_number = :o WHERE id = :c"), {"o": org_number, "c": company})
  values = {**SETTINGS, **settings}
  assignments = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE company_settings SET {assignments} WHERE company_id = :c"), {**values, "c": company})


NORDEA_IDS = {"nordea_signer_id": "NB10000123456", "nordea_agreement_id": "NB123456"}

NOTHING_TO_PAY = "Rättelsen ger ingen skillnad att betala ut jämfört med den tidigare körningen."

PAYING_ACCOUNT = "api.cash_accounts.paying_account.resolve_paying_account"
FILE_IDS = "api.cash_accounts.initiating_party.resolve_bank_file_ids"


async def two_accounts(session: AsyncSession, company: UUID, savings_iban: str) -> UUID:
  """The primary 1930 without an IBAN beside a savings account that has one (makePayingCashAccount); 1930's id."""
  await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": company})
  base = {"company_id": company, "currency": "SEK", "enabled": True, "source": "manual"}
  primary = await insert_row(session, "cash_accounts", {**base, "name": "Företagskonto", "ledger_account": "1930", "is_primary": True})
  await insert_row(session, "cash_accounts", {**base, "name": "Sparkonto", "ledger_account": "1931", "is_primary": False, "payee_iban": savings_iban})
  return primary


async def correction_run(session: AsyncSession, company: UUID, user: User, *, original_net: float, corrected_net: float) -> tuple[UUID, UUID]:
  """A corrected run that paid Anna `original_net` and its approved correction at `corrected_net`: (correction, Anna)."""
  original = await insert_run(session, company, user.id, period_month=9, payment_date="2026-09-25", status="corrected")
  correction = await insert_run(
    session, company, user.id, period_month=9, payment_date="2026-09-25", status="approved", is_correction=True, corrects_run_id=original
  )
  eid = await insert_employee(session, company, user.id, first_name="Anna", last_name="A", clearing_number="6000", bank_account_number="123456789")
  await insert_run_employee(session, company, original, eid, net_salary=original_net, tax_withheld=6000)
  await insert_run_employee(session, company, correction, eid, net_salary=corrected_net, tax_withheld=6000)
  return correction, eid


async def approved_run(
  session: AsyncSession, company: UUID, user: User, *, period_month: int = 4, payment_date: str = "2026-04-24", status: str = "approved"
) -> UUID:
  return await insert_run(session, company, user.id, period_month=period_month, payment_date=payment_date, status=status)


async def add_employee(
  session: AsyncSession,
  company: UUID,
  user: User,
  run_id: UUID,
  *,
  first_name: str = "Anna",
  last_name: str = "Test",
  clearing: str | None = "6000",
  account: str | None = "123456789",
  spec: int | None = 1,
  net: float = 20000,
  tax: float = 6000,
) -> UUID:
  eid = await insert_employee(
    session, company, user.id, first_name=first_name, last_name=last_name, clearing_number=clearing, bank_account_number=account, specification_number=spec
  )
  await insert_run_employee(session, company, run_id, eid, net_salary=net, tax_withheld=tax)
  return eid


async def archived(session: AsyncSession, run_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_payment_files WHERE salary_run_id = :r", r=run_id)


async def stamped(session: AsyncSession, run_id: UUID) -> Any:
  return (await session.execute(text("SELECT payment_file_format FROM salary_runs WHERE id = :r"), {"r": run_id})).scalar_one()


class TestBankList:
  URL = "/salary/runs/{}/payment/bank-list"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "GET", self.URL.format(run_id))).status_code == 401

  async def test_returns_400_for_an_unknown_format(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    res = await client.get(self.URL.format(run_id), params={"format": "csv"})
    assert res.status_code == 400

  async def test_returns_404_salary_run_not_found_for_an_unknown_run(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(self.URL.format("00000000-0000-0000-0000-000000000001"))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"

  async def test_refuses_with_the_builder_reason_naming_the_employees(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company)
    run_id = await approved_run(session, company, user)
    await add_employee(session, company, user, run_id, clearing="12")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 422
    body = res.json()
    assert body["error"]["code"] == "SALARY_RUN_PAYMENT_FILE_EMPLOYEE_BANK_INVALID"
    assert "Anna Test" in body["error"]["message"]
    assert "123456789" not in res.text

  @pytest.mark.needs_stub(PAYING_ACCOUNT)
  async def test_refuses_naming_the_paying_account_in_both_languages_when_it_has_no_iban(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company)
    primary = await two_accounts(session, company, SETTINGS["iban"])
    run_id = await approved_run(session, company, user)
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 422
    error = res.json()["error"]
    assert error["code"] == "SALARY_RUN_PAYMENT_FILE_MISSING_BANK_DETAILS"
    assert error["message"] == (
      "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
    )
    assert error["message_en"] == (
      "The payment file pays from Företagskonto (1930), but the account has no IBAN. "
      + "Fill in its IBAN under Settings → Invoices, Bank accounts for customer invoices."
    )
    assert (error["details"]["account"]["cash_account_id"], error["details"]["account"]["ledger_account"]) == (str(primary), "1930")

  async def test_returns_the_payee_lines_and_total_without_archiving_or_stamping(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company)
    run_id = await approved_run(session, company, user)
    eid = await add_employee(session, company, user, run_id)
    res = await client.get(self.URL.format(run_id), params={"format": "bg_lb"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert {k: data[k] for k in ("format", "periodLabel", "paymentDate", "employeeCount", "totalAmount")} == {
      "format": "bg_lb",
      "periodLabel": "2026-04",
      "paymentDate": "2026-04-24",
      "employeeCount": 1,
      "totalAmount": 20000,
    }
    assert {k: data["payer"][k] for k in ("name", "account")} == {"name": "Testbolaget AB", "account": "5050-1055"}
    assert data["payees"] == [{"employeeId": str(eid), "name": "Anna Test", "maskedAccount": "6000-****6789", "amount": 20000, "reference": "000018"}]
    assert data["correction"] is None
    assert "content" not in data
    assert "123456789" not in res.text
    assert await archived(session, run_id) == 0
    assert await stamped(session, run_id) is None


def pdf_text(pdf: bytes) -> str:
  doc = pdfium.PdfDocument(pdf)
  try:
    return "\n".join(doc[i].get_textpage().get_text_range() for i in range(len(doc)))
  finally:
    doc.close()


class TestBankListPdf:
  URL = "/salary/runs/{}/payment/bank-list/pdf"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "GET", self.URL.format(run_id))).status_code == 401

  async def test_returns_400_for_an_unknown_format(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    res = await client.get(self.URL.format(run_id), params={"format": "xml"})
    assert res.status_code == 400
    assert res.headers["Content-Type"].startswith("application/json")

  async def test_returns_404_salary_run_not_found_for_an_unknown_run(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(self.URL.format("00000000-0000-0000-0000-000000000001"))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"

  async def test_returns_409_for_a_run_whose_payment_file_cannot_be_generated_yet(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await approved_run(session, company, user, status="draft")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "SALARY_RUN_PAYMENT_FILE_NOT_READY"

  async def test_renders_the_bank_list_without_archiving_or_stamping(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company)
    run_id = await approved_run(session, company, user)
    await add_employee(session, company, user, run_id)
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "application/pdf"
    assert "banklista_lon_2026-04_pain001.pdf" in res.headers["Content-Disposition"]
    printed = pdf_text(res.content)
    for expected in ("Banklista", "Anna Test", "6000-****6789", "20 000,00", "Summa (1 betalningar)", "Sida 1 av 1", "Testbolaget AB"):
      assert expected in printed, expected
    assert "123456789" not in printed
    assert await archived(session, run_id) == 0
    assert await stamped(session, run_id) is None


class TestDebtorRefusals:
  """What the routes answer for each verdict of banking's stubs: not TS cases, the TS ones wait for the stubs."""

  ACCOUNT = {"cash_account_id": None, "name": "Företagskonto", "ledger_account": "1930", "iban_last4": None}

  @pytest.fixture
  def paying(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    answers: dict[str, Any] = {
      "paying": {"ok": True, "account": {**self.ACCOUNT, "iban": "SE4550000000058398257466", "bic": "NDEASESS", "bic_derived": True}},
      "ids": {"ok": True, "ids": {"swedbank": None, "nordeaSignerId": "NB1", "nordeaAgreementId": "NB2"}},
    }

    async def resolve(*_args: Any, **kwargs: Any) -> Any:
      answers["booked"] = kwargs["booked_ledger_account"]
      return answers["paying"]

    monkeypatch.setattr(build_payment_file, "resolve_paying_account", resolve)
    monkeypatch.setattr(build_payment_file, "resolve_bank_file_ids", lambda _bic, _settings: answers["ids"])
    monkeypatch.setattr(build_payment_file, "paying_account_summary", lambda account: {k: account[k] for k in self.ACCOUNT})
    monkeypatch.setattr(build_payment_file, "paying_account_missing_sv", lambda missing, _account: f"saknar {missing}")
    monkeypatch.setattr(build_payment_file, "paying_account_missing_en", lambda missing, _account: f"lacks {missing}")
    monkeypatch.setattr(build_payment_file, "derived_bic_warning_sv", lambda account: f"härledd {account['bic']}")
    return answers

  @pytest.mark.parametrize("missing", ["iban", "bic"])
  async def test_the_paying_account_s_own_sentence_reaches_both_doors(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, paying: dict[str, Any], missing: str
  ) -> None:
    paying["paying"] = {"ok": False, "missing": missing, "account": self.ACCOUNT}
    run_id = await approved_run(session, company, user)
    res = await client.get(TestPain001.URL.format(run_id))
    assert (res.status_code, res.json()) == (400, {"error": f"saknar {missing}"})
    listed = await client.get(TestBankList.URL.format(run_id))
    assert listed.status_code == 422
    error = listed.json()["error"]
    assert (error["message"], error["message_en"]) == (f"saknar {missing}", f"lacks {missing}")
    assert (error["details"]["problem"], error["details"]["account"]) == (f"{missing}_missing", self.ACCOUNT)

  @pytest.mark.parametrize(
    ("missing", "message"),
    [
      ("swedbank_ids", build_payment_file.SWEDBANK_IDS_MISSING_SV),
      ("nordea_signer_id", NORDEA_SIGNER_ID_MISSING_SV),
      ("nordea_agreement_id", NORDEA_AGREEMENT_ID_MISSING_SV),
    ],
  )
  async def test_the_ids_the_debtor_bank_requires_are_asked_for(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, paying: dict[str, Any], missing: str, message: str
  ) -> None:
    paying["ids"] = {"ok": False, "missing": missing, "fields": [missing]}
    run_id = await approved_run(session, company, user)
    res = await client.get(TestPain001.URL.format(run_id))
    assert (res.status_code, res.json()) == (400, {"error": message})
    assert (await client.get(TestBankList.URL.format(run_id))).json()["error"]["message"] == message

  async def test_the_file_pays_from_the_resolved_account(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, paying: dict[str, Any]
  ) -> None:
    await set_company(session, company, iban="SE7150000000058391234567", bic="ESSESESS")
    run_id = await approved_run(session, company, user)
    await add_employee(session, company, user, run_id)
    data = (await client.get(TestBankList.URL.format(run_id))).json()["data"]
    assert (data["payer"]["account"], data["payer"]["cashAccount"]) == ("SE4550000000058398257466", self.ACCOUNT)
    assert "härledd NDEASESS" in data["warnings"]
    assert paying["booked"] is None

  async def test_a_failed_account_read_is_a_500(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def fail(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(build_payment_file, "resolve_paying_account", fail)
    run_id = await approved_run(session, company, user)
    res = await client.get(TestPain001.URL.format(run_id))
    assert (res.status_code, res.json()["error"]) == (500, "Kunde inte läsa bankkontot som betalfilen betalar från. Försök igen.")


class TestPain001:
  URL = "/salary/runs/{}/payment/pain001"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "GET", self.URL.format(run_id))).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.get(self.URL.format(run_id))).status_code == 403

  async def test_returns_400_and_makes_no_file_when_a_correction_run_has_no_difference_to_pay(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS", **NORDEA_IDS)
    run_id, _ = await correction_run(session, company, user, original_net=20000, corrected_net=20000)
    res = await client.get(self.URL.format(run_id))
    assert (res.status_code, res.json()["error"]) == (400, NOTHING_TO_PAY)
    assert await archived(session, run_id) == 0

  async def test_returns_404_when_the_run_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(self.URL.format("00000000-0000-0000-0000-000000000001"))
    assert res.status_code == 404

  async def test_returns_400_naming_the_employee_whose_details_name_no_payable_account(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS", **NORDEA_IDS)
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    await add_employee(session, company, user, run_id, first_name="Lena", last_name="L", clearing="5037", account="96123456789")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    assert res.json()["error"] == "Lena L: kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna."
    assert "96123456789" not in res.text
    assert await archived(session, run_id) == 0

  @pytest.mark.needs_stub(FILE_IDS)
  async def test_asks_for_the_swedbank_ids_when_a_swedbank_company_has_not_entered_them(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", iban="SE4580000832790000012345", bic="SWEDSESS")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    error = res.json()["error"]
    assert "SignerID" in error
    assert "Inställningar → Fakturor" in error
    assert await archived(session, run_id) == 0

  @pytest.mark.needs_stub(FILE_IDS)
  async def test_asks_for_the_nordea_signer_id_when_a_nordea_company_has_not_entered_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    error = res.json()["error"]
    assert "Signer ID" in error
    assert "Inställningar → Fakturor" in error
    assert await archived(session, run_id) == 0

  @pytest.mark.needs_stub(FILE_IDS)
  async def test_asks_for_the_nordea_agreement_id_when_only_the_signer_id_is_entered(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS", nordea_signer_id="NB10000123456")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    error = res.json()["error"]
    assert "avtals-ID" in error
    assert "Inställningar → Fakturor" in error
    assert await archived(session, run_id) == 0

  @pytest.mark.needs_stub(PAYING_ACCOUNT)
  async def test_names_the_paying_account_and_where_its_iban_is_filled_when_it_has_none(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", iban="SE7150000000058391234567", bic="ESSESESS")
    # The settings IBAN is the savings account's: with two accounts the primary's missing IBAN is never filled from it.
    await two_accounts(session, company, "SE7150000000058391234567")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    assert res.json()["error"] == (
      "Betalfilen betalar från Företagskonto (1930), men kontot saknar IBAN. Fyll i kontots IBAN under Inställningar → Fakturor, Bankkonton för kundfakturor."
    )
    assert await archived(session, run_id) == 0

  async def test_carries_a_5_digit_clearing_with_a_10_digit_account(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS", **NORDEA_IDS)
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    await add_employee(session, company, user, run_id, first_name="Sara", last_name="S", clearing="8327-9", account="9612345678")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    assert "<MmbId>8327</MmbId>" in res.text
    assert "<Id>99612345678</Id>" in res.text

  async def test_generates_a_pain001_file_for_an_approved_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS", **NORDEA_IDS)
    run_id = await approved_run(session, company, user, period_month=3, payment_date="2026-03-25")
    await add_employee(session, company, user, run_id, clearing="1234", account="567890")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "application/xml; charset=utf-8"
    assert "pain001_lon_2026-03.xml" in res.headers["Content-Disposition"]
    assert await archived(session, run_id) == 1
    assert await stamped(session, run_id) == "pain001"

  @pytest.mark.needs_stub(FILE_IDS)
  async def test_a_nordea_company_s_file_names_the_sender_by_its_signer_id(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # The last assertion of the case above in the TS (the generator's arguments), read from the file.
    await set_company(session, company, org_number="5560000000", bic="NDEASESS", **NORDEA_IDS)
    run_id = await approved_run(session, company, user, period_month=3, payment_date="2026-03-25")
    await add_employee(session, company, user, run_id, clearing="1234", account="567890")
    res = await client.get(self.URL.format(run_id))
    assert "<Othr><Id>NB10000123456</Id><SchmeNm><Cd>CUST</Cd></SchmeNm></Othr>" in res.text
    assert "<Othr><Id>NB123456</Id><SchmeNm><Cd>BANK</Cd></SchmeNm></Othr>" in res.text


class TestPain001NewVersion:
  """crm#1219: a new version of the run's pain.001, only with the confirmation."""

  URL = TestPain001.URL
  CONFIRMED = {"confirm_previous_not_approved": True}

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "POST", self.URL.format(run_id), json=self.CONFIRMED)).status_code == 401

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({}, id="no body field"),
      pytest.param({"confirm_previous_not_approved": False}, id="a false confirmation"),
      pytest.param({"confirm_previous_not_approved": True, "version": 7}, id="an unknown field"),
    ],
  )
  async def test_returns_400_and_builds_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, body: dict[str, Any]
  ) -> None:
    await set_company(session, company)
    run_id = await approved_run(session, company, user)
    await add_employee(session, company, user, run_id)
    assert (await client.post(self.URL.format(run_id), json=body)).status_code == 400
    assert await archived(session, run_id) == 0

  async def test_returns_404_when_the_run_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(self.URL.format("00000000-0000-0000-0000-000000000001"), json=self.CONFIRMED)
    assert res.status_code == 404

  async def test_makes_the_next_version_with_new_ids_and_archives_it_with_the_confirmation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", iban="SE7212000000012200111878", bic="DABASESX")
    run_id = await approved_run(session, company, user, period_month=10, payment_date="2026-10-23")
    await add_employee(session, company, user, run_id, clearing="1344", account="2045678")
    first = await client.get(self.URL.format(run_id))
    assert "<MsgId>FORTKNOX-5560000000-2026-10</MsgId>" in first.text

    res = await client.post(self.URL.format(run_id), json=self.CONFIRMED)
    assert res.status_code == 200
    assert "pain001_lon_2026-10_v2.xml" in res.headers["Content-Disposition"]
    assert "<MsgId>LON-5560000000-2026-10-V2</MsgId>" in res.text
    stored = (
      await session.execute(
        text("SELECT version, previous_not_approved_confirmed, user_id FROM salary_payment_files WHERE salary_run_id = :r ORDER BY version"), {"r": run_id}
      )
    ).all()
    assert [tuple(r) for r in stored] == [(1, False, user.id), (2, True, user.id)]

    # Every later download is the run's current version, the same message to the bank.
    again = await client.get(self.URL.format(run_id))
    assert "<MsgId>LON-5560000000-2026-10-V2</MsgId>" in again.text
    assert "pain001_lon_2026-10_v2.xml" in again.headers["Content-Disposition"]


class TestBgLb:
  URL = "/salary/runs/{}/payment/bg-lb"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "GET", self.URL.format(run_id))).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.get(self.URL.format(run_id))).status_code == 403

  async def test_returns_400_pointing_at_the_invoicing_settings_when_bankgiro_is_empty(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, bankgiro=None)
    run_id = await approved_run(session, company, user, period_month=3, payment_date="2026-03-25")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    # The message names where the setting lives: the settings overview shows a registry bankgiro this route ignores.
    assert "Inställningar → Fakturor" in res.json()["error"]

  async def test_returns_400_and_makes_no_file_when_a_correction_run_has_no_difference_to_pay(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company)
    run_id, _ = await correction_run(session, company, user, original_net=20000, corrected_net=20000)
    res = await client.get(self.URL.format(run_id))
    assert (res.status_code, res.json()["error"]) == (400, NOTHING_TO_PAY)
    assert await archived(session, run_id) == 0

  async def test_a_correction_run_s_file_pays_only_the_difference(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # Not a TS case of this route: the rule the case above rests on, end to end.
    await set_company(session, company)
    run_id, eid = await correction_run(session, company, user, original_net=20000, corrected_net=21000.5)
    removed = await insert_employee(
      session, company, user.id, personnummer="190203050009", first_name="Bertil", last_name="B", clearing_number="6000", bank_account_number="123456789"
    )
    original = (await session.execute(text("SELECT corrects_run_id FROM salary_runs WHERE id = :r"), {"r": run_id})).scalar_one()
    await insert_run_employee(session, company, original, removed, net_salary=300, tax_withheld=0)
    data = (await client.get(TestBankList.URL.format(run_id), params={"format": "bg_lb"})).json()["data"]
    assert [(p["employeeId"], p["amount"]) for p in data["payees"]] == [(str(eid), 1000.5)]
    assert data["totalAmount"] == 1000.5
    assert data["correction"] == {"correctsRunId": str(original), "overpaid": [{"employee_id": str(removed), "name": "Bertil B", "amount": 300}]}
    assert data["warnings"][1:] == [
      "Rättelse: endast skillnaden mot den tidigare körningen betalas ut.",
      "Enligt rättelsen har Bertil B (300\xa0kr) fått för mycket utbetalt; det ingår inte i betalningen och dras inte av automatiskt, så hantera det separat.",
    ]

  async def test_refuses_with_409_while_the_run_is_paid_through_the_bank(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # Not a TS case of this route: the archive trigger's HINT, raised here without the payment orders behind it.
    await set_company(session, company)
    run_id = await approved_run(session, company, user)
    await add_employee(session, company, user, run_id)
    await session.execute(
      text(
        "CREATE FUNCTION pg_temp.in_bank() RETURNS trigger LANGUAGE plpgsql AS "
        + "$$ BEGIN RAISE EXCEPTION 'paid' USING ERRCODE = 'check_violation', HINT = 'salary_run_in_bank_payment'; END $$"
      )
    )
    await session.execute(text("CREATE TRIGGER in_bank BEFORE INSERT ON salary_payment_files FOR EACH ROW EXECUTE FUNCTION pg_temp.in_bank()"))
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 409
    assert res.json()["error"].startswith("Lönen betalas via banken.")
    assert await stamped(session, run_id) is None

  async def test_returns_404_when_the_run_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(self.URL.format("00000000-0000-0000-0000-000000000001"))
    assert res.status_code == 404

  async def test_carries_a_5_digit_swedbank_clearing_with_a_10_digit_account(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # Invented numbers, the support-ticket shape (crm#174): the TK40 account field is 12 wide, nobody is refused.
    # validateBankgiroNumber was mocked to true in the TS; 123-4567 fails its check digit, so a valid bankgiro stands in.
    await set_company(session, company, bankgiro="5050-1055")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    await add_employee(session, company, user, run_id, first_name="Anna", last_name="A", clearing="6000", account="1234567", spec=1)
    await add_employee(session, company, user, run_id, first_name="Sara", last_name="S", clearing="8327-9", account="9612345678", spec=2)
    await add_employee(session, company, user, run_id, first_name="Sven", last_name="T", clearing="81059", account="9698765432", spec=3)
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    records = res.content.decode("latin-1").split("\r\n")
    tk14 = [r for r in records if r.startswith("14")]
    assert [r[60:80].rstrip() for r in tk14] == ["Anna A", "Sara S", "Sven T"]
    assert [r[6:12] for r in records if r.startswith("40")] == ["000018", "000026", "000034"]

  async def test_generates_a_bankgirot_lb_file_for_an_approved_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # validateBankgiroNumber was mocked to true in the TS; 123-4567 fails its check digit, so a valid bankgiro stands in.
    await set_company(session, company, bankgiro="5050-1055")
    run_id = await approved_run(session, company, user, period_month=3, payment_date="2026-03-25")
    await add_employee(session, company, user, run_id, clearing="1234", account="567890")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "text/plain; charset=iso-8859-1"
    assert "bg_lb_lon_2026-03.txt" in res.headers["Content-Disposition"]
    assert await archived(session, run_id) == 1
    assert await stamped(session, run_id) == "bg_lb"
