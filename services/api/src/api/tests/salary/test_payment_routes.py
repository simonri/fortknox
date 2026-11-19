"""Ports of src/app/api/salary/runs/[id]/payment/{bank-list,bank-list/pdf,bg-lb,pain001}/__tests__/route.test.ts
(5 + 5 + 6 + 6 cases).

The TS tests queued the builder's reads and, for the downloads, stubbed the generators and the net-payout helper; here
the run, company, settings and employees are rows and the real generators run (their bytes are pinned by
tests/parity/salary). Where a TS case asserted the stubbed generator's arguments, the case reads the file it wrote.
"""

from typing import Any
from uuid import UUID

import httpx
import pypdfium2 as pdfium
import pytest
from api.models.user import User
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_run, insert_run_employee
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


class TestPain001:
  URL = "/salary/runs/{}/payment/pain001"

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    assert (await anonymous(app, "GET", self.URL.format(run_id))).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await approved_run(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.get(self.URL.format(run_id))).status_code == 403

  async def test_returns_404_when_the_run_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(self.URL.format("00000000-0000-0000-0000-000000000001"))
    assert res.status_code == 404

  async def test_returns_400_naming_the_employee_whose_details_name_no_payable_account(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    await add_employee(session, company, user, run_id, first_name="Lena", last_name="L", clearing="5037", account="96123456789")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 400
    assert res.json()["error"] == "Lena L: kontonumret är ogiltigt (5-10 siffror, utan clearingnummer). Rätta bankuppgifterna."
    assert "96123456789" not in res.text
    assert await archived(session, run_id) == 0

  async def test_carries_a_5_digit_clearing_with_a_10_digit_account(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS")
    run_id = await approved_run(session, company, user, period_month=9, payment_date="2026-09-25")
    await add_employee(session, company, user, run_id, first_name="Sara", last_name="S", clearing="8327-9", account="9612345678")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    assert "<MmbId>8327</MmbId>" in res.text
    assert "<Id>99612345678</Id>" in res.text

  async def test_generates_a_pain001_file_for_an_approved_run(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await set_company(session, company, org_number="5560000000", bic="NDEASESS")
    run_id = await approved_run(session, company, user, period_month=3, payment_date="2026-03-25")
    await add_employee(session, company, user, run_id, clearing="1234", account="567890")
    res = await client.get(self.URL.format(run_id))
    assert res.status_code == 200
    assert res.headers["Content-Type"] == "application/xml; charset=utf-8"
    assert "pain001_lon_2026-03.xml" in res.headers["Content-Disposition"]
    assert await archived(session, run_id) == 1
    assert await stamped(session, run_id) == "pain001"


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
    assert "Inställningar → Fakturering" in res.json()["error"]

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
