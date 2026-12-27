"""Port of src/lib/bokslut/forenklat-arsbokslut/__tests__/service.test.ts (10 cases): the periods, settings, inputs and invoices
are Postgres', the trial balances and the kundreskontra are planted as the TS mocked them. With it, what the PDF prints around
those cases, and the dashboard route over the real service."""

from collections.abc import Mapping
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing.forenklat_arsbokslut import (
  ForenklatArsbokslut,
  ForenklatArsbokslutFile,
  build_forenklat_arsbokslut,
  get_forenklat_arsbokslut,
  get_forenklat_arsbokslut_pdf_file,
)
from api.closing.forenklat_arsbokslut.pdf import render_forenklat_arsbokslut_html
from api.common.pdf.render import html_to_pdf
from api.models.user import User
from api.reports import ledgers
from api.reports import service as reports
from api.sie import service as sie
from api.tests.closing.dispositions_books import Row, books_company
from api.tests.fixtures.pg import insert_company_member, insert_fiscal_period, set_active_company
from api.tests.invoicing.pdf_doc import pdf_page_texts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Medlemsavgifter 50 000, costs 30 000: överskott 20 000 on 2069.
RESULT = {"3901": -50_000, "5010": 30_000}
BALANCE = {"1930": 120_000, "2440": -10_000, "2067": -90_000}
PREVIOUS_BALANCE = {"1930": 90_000, "2067": -90_000}


def rows(balances: Mapping[str, int]) -> list[Row]:
  return [
    {
      "account_number": number,
      "account_name": f"Konto {number}",
      "account_class": int(number[0]),
      "closing_debit": max(balance, 0),
      "closing_credit": max(-balance, 0),
    }
    for number, balance in balances.items()
  ]


class ErrorLog:
  def __init__(self) -> None:
    self.errors: list[str] = []

  def error(self, event: str, **_: Any) -> None:
    self.errors.append(event)


class Forening:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, previous: str, period: str) -> None:
    self.session, self.user_id, self.company_id, self.previous, self.period = session, user_id, company_id, previous, period
    self.log = ErrorLog()
    self.unreadable: set[str] = set()
    # The trial balances asked for (period, closing entry mode) and the balansdagar of the kundreskontra.
    self.balances_read: list[tuple[str, str]] = []
    self.ledger_read: list[str | None] = []
    self.unpaid: list[Row] | None = []

  async def trial_balance(self, _session: Any, _company_id: Any, period_id: str, *, closing_entry: str) -> Row:
    self.balances_read.append((period_id, closing_entry))
    if period_id in self.unreadable:
      # A failed read as the database fails it: the transaction is unusable until its savepoint is rolled back.
      await self.session.execute(text("SELECT 1 / 0"))
    if period_id == self.previous:
      return {"rows": rows(PREVIOUS_BALANCE)}
    return {"rows": rows({**BALANCE, "2069": -20_000} if closing_entry == "include" else {**RESULT, **BALANCE})}

  async def ar_ledger(self, _session: Any, _company_id: Any, as_of_date: str | None = None) -> Row:
    self.ledger_read.append(as_of_date)
    if self.unpaid is None:
      await self.session.execute(text("SELECT 1 / 0"))
    return {"entries": [{"invoices": self.unpaid}] if self.unpaid else []}

  async def confirm(self) -> None:
    await self.session.execute(
      text("""
        INSERT INTO forenklat_arsbokslut_inputs
          (company_id, fiscal_period_id, eligibility_confirmed_at, eligibility_confirmed_by, notes, signatories, updated_by)
        VALUES (:c, :p, CAST('2027-03-01T10:00:00Z' AS timestamptz), :u, 'Not 1 Eget kapital: ändamålsbestämda medel ingår med 10 000 kr.',
                '[{"name": "Ledamot A", "role": "ordförande"}, {"name": "Ledamot B", "role": null}]', :u)
      """),
      {"c": self.company_id, "p": UUID(self.period), "u": self.user_id},
    )

  async def become(self, entity_type: str) -> None:
    await self.session.execute(text("UPDATE company_settings SET entity_type = :e WHERE company_id = :c"), {"e": entity_type, "c": self.company_id})

  async def invoice(self, number: str, revenue_account: str) -> None:
    """An unpaid customer invoice in the kundreskontra with one line on the revenue account."""
    ids = {"id": uuid4(), "customer": uuid4(), "c": self.company_id, "u": self.user_id}
    await self.session.execute(
      text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:customer, :u, :c, 'Medlem', 'individual')"),
      ids,
    )
    await self.session.execute(
      text("""
        INSERT INTO invoices (id, company_id, user_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount, total)
        VALUES (:id, :c, :u, :customer, :number, '2026-12-01', '2026-12-31', 'sent', 'SEK', 500, 0, 500)
      """),
      {**ids, "number": number},
    )
    await self.session.execute(
      text(
        "INSERT INTO invoice_items (invoice_id, description, quantity, unit_price, line_total, revenue_account) VALUES (:id, 'Avgift', 1, 500, 500, :account)"
      ),
      {**ids, "account": revenue_account},
    )
    assert self.unpaid is not None
    self.unpaid.append({"invoice_id": str(ids["id"]), "invoice_number": number})

  async def build(self) -> ForenklatArsbokslut:
    return await build_forenklat_arsbokslut(self.session, self.company_id, self.period)

  def ctx(self) -> OperationContext:
    return OperationContext(self.session, self.company_id, self.user_id, self.log)  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def forening(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Forening:
  """An ideell förening with 2025 and a closed 2026, whose eligibility nobody has confirmed yet."""
  user_id, company_id, previous = await books_company(session, "2025-01-01", "2025-12-31", "ideell_forening")
  await session.execute(text("UPDATE company_settings SET company_name = 'Testföreningen', org_number = '8020001234' WHERE company_id = :c"), {"c": company_id})
  period = await insert_fiscal_period(session, user_id, company_id, period_start=date(2026, 1, 1), period_end=date(2026, 12, 31), name="2026", is_closed=True)
  forening = Forening(session, user_id, company_id, previous, str(period))
  monkeypatch.setattr(reports, "generate_trial_balance", forening.trial_balance)
  monkeypatch.setattr(ledgers, "generate_ar_ledger", forening.ar_ledger)
  return forening


@pytest_asyncio.fixture
async def confirmed(forening: Forening) -> Forening:
  await forening.confirm()
  return forening


def codes(checks: Any) -> list[str]:
  return [check["code"] for check in checks]


class TestBuild:
  async def test_builds_the_statements_the_inputs_and_no_blockers_for_a_closed_confirmed_year(self, confirmed: Forening) -> None:
    report = await confirmed.build()
    assert report["regelverk"] == "BFNAR 2010:1"
    assert report["company"] == {"name": "Testföreningen", "org_number": "8020001234"}
    assert report["fiscal_period"] == {
      "fiscal_period_id": confirmed.period,
      "name": "2026",
      "period_start": "2026-01-01",
      "period_end": "2026-12-31",
      "is_closed": True,
    }
    assert report["previous_period"] == {
      "fiscal_period_id": confirmed.previous,
      "name": "Räkenskapsår 2025",
      "period_start": "2025-01-01",
      "period_end": "2025-12-31",
    }
    assert report["totals"]["aretsOverUnderskott"] == {"current": 20_000, "previous": 0}
    assert report["eligibility"] == {"confirmed": True, "confirmed_at": "2027-03-01T10:00:00+00:00"}
    assert len(report["signatories"]) == 2
    assert report["blockers"] == []
    assert report["warnings"] == []
    # The two variants, both for each year.
    assert sorted(confirmed.balances_read) == sorted(
      (period, mode) for period in (confirmed.period, confirmed.previous) for mode in ("exclude-final", "include")
    )

  async def test_blocks_the_document_until_the_eligibility_is_confirmed(self, forening: Forening) -> None:
    report = await forening.build()
    assert report["eligibility"]["confirmed"] is False
    assert codes(report["blockers"]) == ["ELIGIBILITY_NOT_CONFIRMED"]
    assert "BFL 6 kap. 3 §" in report["blockers"][0]["message"]

  async def test_warns_about_medlemsavgifter_still_invoiced_and_unpaid_on_the_balansdag(self, confirmed: Forening) -> None:
    await confirmed.invoice("1042", "3001")
    await confirmed.invoice("1043", "3901")
    report = await confirmed.build()
    assert confirmed.ledger_read == ["2026-12-31"]
    assert codes(report["warnings"]) == ["MEMBER_FEE_RECEIVABLES"]
    message = report["warnings"][0]["message"]
    assert message.startswith("Faktura 1043 med medlemsavgift (konto 3901) var obetald på balansdagen.")

  async def test_names_five_unpaid_medlemsavgift_invoices_and_counts_the_rest(self, confirmed: Forening) -> None:
    for number in range(1, 8):
      await confirmed.invoice(str(number), "3901")
    message = (await confirmed.build())["warnings"][0]["message"]
    assert message.startswith("Fakturorna 1, 2, 3, 4, 5 och 2 till med medlemsavgift (konto 3901) var obetalda på balansdagen.")

  async def test_says_when_the_kundreskontra_could_not_be_read(self, confirmed: Forening) -> None:
    confirmed.unpaid = None
    report = await confirmed.build()
    assert codes(report["warnings"]) == ["MEMBER_FEE_RECEIVABLES"]
    assert "Kundreskontran kunde inte läsas" in report["warnings"][0]["message"]

  async def test_keeps_going_without_comparatives_when_the_previous_year_cannot_be_read(self, confirmed: Forening) -> None:
    confirmed.unreadable = {confirmed.previous}
    report = await confirmed.build()
    assert report["previous_period"] is None
    assert codes(report["warnings"]) == ["COMPARATIVE_YEAR_UNAVAILABLE"]
    # The failed read took nothing else with it: the session is still usable.
    confirmed.unreadable = set()
    assert (await confirmed.build())["warnings"] == []


class TestDoors:
  async def test_answers_the_report(self, confirmed: Forening) -> None:
    outcome = await get_forenklat_arsbokslut(confirmed.ctx(), confirmed.period)
    assert outcome.ok
    assert outcome.data["regelverk"] == "BFNAR 2010:1"

  async def test_refuses_a_form_that_does_not_prepare_one(self, confirmed: Forening) -> None:
    await confirmed.become("aktiebolag")
    outcome = await get_forenklat_arsbokslut(confirmed.ctx(), confirmed.period)
    assert outcome == OperationOutcome(ok=False, code="FORENKLAT_ARSBOKSLUT_WRONG_LEGAL_FORM")

  async def test_answers_404_for_a_period_that_is_not_the_companys(self, session: AsyncSession, confirmed: Forening) -> None:
    _, _, foreign = await books_company(session, "2026-01-01", "2026-12-31", "ideell_forening")
    assert await get_forenklat_arsbokslut(confirmed.ctx(), foreign) == OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND")

  async def test_maps_an_unexpected_failure_to_report_generation_failed_and_logs_it(self, confirmed: Forening) -> None:
    confirmed.unreadable = {confirmed.period}
    assert await get_forenklat_arsbokslut(confirmed.ctx(), confirmed.period) == OperationOutcome(ok=False, code="REPORT_GENERATION_FAILED")
    assert confirmed.log.errors == ["förenklat årsbokslut generation failed"]
    # The session is usable again.
    confirmed.unreadable = set()
    assert (await confirmed.build())["blockers"] == []


class TestPdfFile:
  async def test_refuses_the_pdf_with_the_reasons_while_a_blocker_holds(self, forening: Forening) -> None:
    outcome = await get_forenklat_arsbokslut_pdf_file(forening.ctx(), forening.period)
    assert (outcome.ok, outcome.code) == (False, "FORENKLAT_ARSBOKSLUT_BLOCKED")
    assert "Bekräfta" in outcome.details["reason"]
    assert codes(outcome.details["blockers"]) == ["ELIGIBILITY_NOT_CONFIRMED"]

  async def test_renders_the_bilaga_2_document_with_comparatives_notes_and_one_signature_block_per_ledamot(self, confirmed: Forening) -> None:
    outcome = await get_forenklat_arsbokslut_pdf_file(confirmed.ctx(), confirmed.period)
    assert outcome.ok
    file: ForenklatArsbokslutFile = outcome.data
    assert (file.filename, file.content_type) == ("forenklat-arsbokslut-2026-12-31.pdf", "application/pdf")
    assert file.bytes.startswith(b"%PDF-")
    printed = " ".join(pdf_page_texts(file.bytes))
    for expected in (
      "Testföreningen",
      "Förenklat årsbokslut för räkenskapsåret 2026-01-01 - 2026-12-31",
      "Organisationsnummer 802000-1234",
      "Resultaträkning 2026-01-01 - 2026-12-31 2025-01-01 - 2025-12-31",
      "Medlemsavgifter 50 000,00 0,00",
      "Övriga externa kostnader -30 000,00 0,00",
      "Årets över-/underskott 20 000,00 0,00",
      "Balansräkning 2026-12-31 2025-12-31",
      "Summa eget kapital och skulder 120 000,00 90 000,00",
      "Tilläggsupplysningar",
      "Not 1 Eget kapital",
      "Beslutat",
      "Ledamot A",
      "ordförande",
      "Ledamot B",
      "Sida 1 av",
    ):
      assert expected in printed
    assert printed.count("Datum") == 2
    # The posts are the document: never an account number.
    assert "3901" not in printed
    assert "1930" not in printed

  async def test_prints_one_column_in_the_first_year_and_four_blank_signature_blocks_without_ledamoter(self, confirmed: Forening) -> None:
    first: ForenklatArsbokslut = {
      **await confirmed.build(),
      "company": {"name": "Testföreningen", "org_number": None},
      "previous_period": None,
      "notes": None,
      "signatories": [],
    }
    printed = " ".join(pdf_page_texts(html_to_pdf(render_forenklat_arsbokslut_html(first))))
    assert "Medlemsavgifter 50 000,00 Summa intäkter 50 000,00 " in printed
    assert "2025" not in printed
    assert "Tilläggsupplysningar" not in printed
    assert "Organisationsnummer" not in printed
    assert printed.count("Namnförtydligande") == printed.count("Datum") == 4


class TestRoute:
  async def test_saves_the_confirmation_and_answers_the_report_and_the_pdf(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, forening: Forening, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def lease(_session: Any, _company_id: Any, _purpose: str, read: Any) -> Any:
      return await read()

    monkeypatch.setattr(sie, "with_sie_period_read", lease)
    await insert_company_member(session, forening.company_id, user.id, "member")
    await set_active_company(session, user.id, forening.company_id)
    url = f"/bookkeeping/fiscal-periods/{forening.period}/forenklat-arsbokslut"
    assert (await client.get(f"{url}/pdf")).status_code == 422
    saved = await client.patch(url, json={"eligibility_confirmed": True, "signatories": [{"name": "Ledamot A"}]})
    assert (saved.status_code, saved.json()["data"]["signatories"]) == (200, [{"name": "Ledamot A", "role": None}])
    report = (await client.get(url)).json()["data"]
    assert report["blockers"] == []
    assert report["totals"]["summaTillgangar"] == {"current": 120_000, "previous": 90_000}
    pdf = await client.get(f"{url}/pdf")
    assert (pdf.status_code, pdf.content[:5]) == (200, b"%PDF-")
