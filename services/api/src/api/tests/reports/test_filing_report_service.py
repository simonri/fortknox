"""The service half of src/app/api/v1/companies/[companyId]/reports/__tests__/filing-reports.test.ts (the v1 doors over it, with their
masking and paths, are public_api's): the 404 for a period that is not the company's, the legal-form refusals, the file refusals
and what each door hands its generator. The declarations' generators are answered here, as the TS mocked them; the rest is the real
ledger."""

import io
import zipfile
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.refusal import coded_refusal
from api.reports import behandlingshistorik, bokslutsbilagor, dimension_cross, kassaflodesanalys, periodisk_sammanstallning, vat_declaration
from api.reports import filing_report_service as service
from api.reports.cash_flow_tax import CashFlowTaxAllocationError
from api.reports.ink3 import engine as ink3_engine
from api.reports.ink3.field_table import Ink3PeriodNotSupportedError
from api.tax.ink2 import engine as ink2_engine
from api.tax.ne_bilaga import engine as ne_engine
from api.tax.ne_bilaga.types import NE_BALANS_LABELS
from api.tests.reports.conftest import Books

pytestmark = pytest.mark.asyncio

ELSEWHERE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PNR = "198001011234"
OUTSIDE = "Konto 8470 Egen post (100,00 kr debet) hör inte till någon ruta i NE-bilagan."
UNMAPPED = "Konto 1395 (Övriga långfristiga fordringar) kunde inte mappas till ett SRU-fält."
SENTENCE = "Något gick fel. Försök igen."
YEAR = {"id": ELSEWHERE, "name": "2025", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True}
ADDRESS = {"addressLine1": "Gatan 1", "postalCode": "11122", "city": "Göteborg", "email": "a@b.se"}


def ink2(org_number: str = "556677-8899", blockers: tuple[str, ...] = ()) -> dict[str, Any]:
  return {
    "fiscalYear": YEAR,
    "ink2": {"7011": "20250101", "7012": "20251231", "7104": 1000, "7114": 0, "7132": 0, "7133": 0},
    "ink2r": {"7410": 5000},
    "ink2s": {"7011": "20250101", "7012": "20251231", "7650": 1000},
    "companyInfo": {"companyName": "Testbolaget AB", "orgNumber": org_number, "entityType": "aktiebolag", **ADDRESS},
    "warnings": [],
    "sruBlockers": list(blockers),
  }


def ne(org_number: str = PNR, blockers: tuple[str, ...] = ()) -> dict[str, Any]:
  return {
    "fiscalYear": YEAR,
    "rutor": {f"R{n}": 480_000 if n in (1, 11) else 0 for n in range(1, 12)},
    "companyInfo": {"companyName": "Anna Svensson Konsult", "orgNumber": org_number, "entityType": "enskild_firma", **ADDRESS},
    "warnings": [],
    "sruBlockers": list(blockers),
    "balans": dict.fromkeys(NE_BALANS_LABELS, 0),
    "sida2": {"R12": 480_000, "R13": 0, "R14": 0},
  }


@pytest.fixture
def ctx(books: Books) -> OperationContext:
  return OperationContext(session=books.session, company_id=books.company_id, user_id=books.user_id, log=MagicMock())


@pytest.fixture
def period(books: Books) -> str:
  return str(books.period_id)


def answer(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, value: Any) -> AsyncMock:
  made = AsyncMock(side_effect=value) if isinstance(value, Exception) else AsyncMock(return_value=value)
  monkeypatch.setattr(module, name, made)
  return made


@pytest.fixture
def generators(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
  return {
    "INK2": answer(monkeypatch, ink2_engine, "generate_ink2_declaration", ink2()),
    "NE": answer(monkeypatch, ne_engine, "generate_ne_declaration", ne()),
    "INK3": answer(monkeypatch, ink3_engine, "generate_ink3_underlag", {"beskattningsperiod": "2026P4"}),
  }


def refusal(outcome: OperationOutcome) -> tuple[bool, str | None]:
  return outcome.ok, outcome.code


def files(outcome: OperationOutcome) -> dict[str, bytes]:
  with zipfile.ZipFile(io.BytesIO(outcome.data["bytes"])) as archive:
    return {name: archive.read(name) for name in archive.namelist()}


FORMS = {"INK2": "aktiebolag", "NE": "enskild_firma", "INK3": "ideell_forening"}
DECLARATIONS = {"INK2": service.get_ink2_declaration, "NE": service.get_ne_declaration, "INK3": service.get_ink3_underlag}


class TestThePeriod:
  async def test_the_companys_own(self, ctx: OperationContext, period: str) -> None:
    outcome = await service.load_report_period(ctx, period)
    assert outcome.ok
    assert outcome.data.keys() == {"id", "name", "period_start", "period_end", "is_closed"}
    assert (outcome.data["id"], outcome.data["period_start"], outcome.data["is_closed"]) == (period, "2026-01-01", False)

  async def test_another_companys_is_404_and_an_unreadable_id_a_failure(self, ctx: OperationContext, books: Books, period: str) -> None:
    other = OperationContext(session=ctx.session, company_id=uuid4(), user_id=ctx.user_id, log=ctx.log)
    outcome = await service.load_report_period(other, period)
    assert (refusal(outcome), outcome.details) == ((False, "FISCAL_PERIOD_NOT_FOUND"), {"period_id": period})
    assert refusal(await service.load_report_period(ctx, "nope")) == (False, "REPORT_GENERATION_FAILED")

  async def test_every_report_of_a_period_asks_for_it_before_its_generator_reads(
    self, ctx: OperationContext, generators: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for module, name in (
      (kassaflodesanalys, "generate_kassaflodesanalys_with_statement"),
      (behandlingshistorik, "generate_behandlingshistorik"),
      (dimension_cross, "generate_dimension_cross"),
      (dimension_cross, "fetch_dimension_cross_lines"),
      (vat_declaration, "calculate_vat_declaration"),
    ):
      answer(monkeypatch, module, name, AssertionError("read"))
    axes = {"period_id": ELSEWHERE, "dim_a": "1", "dim_b": "6"}
    outcomes = [
      *[await declare(ctx, ELSEWHERE) for declare in DECLARATIONS.values()],
      await service.get_ink2_sru_file(ctx, ELSEWHERE),
      await service.get_ne_sru_file(ctx, ELSEWHERE),
      await service.get_kassaflodesanalys(ctx, ELSEWHERE),
      await service.get_bokslutsbilagor(ctx, ELSEWHERE),
      await service.get_behandlingshistorik(ctx, {"period_id": ELSEWHERE}),
      await service.get_dimension_pnl(ctx, {"period_id": ELSEWHERE, "dim_no": "6"}),
      await service.get_dimension_cross(ctx, axes),
      await service.get_dimension_cross_lines(ctx, axes),
      await service.get_vat_eskd_file(ctx, {"period_type": "yearly", "year": 2026, "period": 1, "fiscal_period_id": ELSEWHERE}),
    ]
    assert {(refusal(outcome), outcome.details["period_id"]) for outcome in outcomes} == {((False, "FISCAL_PERIOD_NOT_FOUND"), ELSEWHERE)}
    for generate in generators.values():
      generate.assert_not_awaited()


class TestTheDeclarations:
  @pytest.mark.parametrize("asked", FORMS)
  async def test_only_the_form_that_files_it(self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock], asked: str) -> None:
    for form, entity_type in FORMS.items():
      await books.settings(entity_type=entity_type)
      outcome = await DECLARATIONS[asked](ctx, period)
      assert refusal(outcome) == ((True, None) if form == asked else (False, f"TAX_DECL_{asked}_WRONG_LEGAL_FORM"))
    generators[asked].assert_awaited_once_with(books.session, books.company_id, period)

  @pytest.mark.parametrize("asked", FORMS)
  async def test_a_failed_generation_says_why_and_logs_the_error(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock], asked: str
  ) -> None:
    await books.settings(entity_type=FORMS[asked])
    generators[asked].side_effect = RuntimeError("boom")
    outcome = await DECLARATIONS[asked](ctx, period)
    assert refusal(outcome) == (False, "TAX_DECL_GENERATION_FAILED")
    assert "boom" not in str(outcome.details["reason"])
    assert ctx.log.error.call_args.kwargs["error"] == "boom"  # type: ignore[attr-defined]

  async def test_an_ink3_period_without_a_field_table_names_the_covered_ones(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock]
  ) -> None:
    await books.settings(entity_type="ideell_forening")
    generators["INK3"].side_effect = Ink3PeriodNotSupportedError("2025P4", ["2026P4", "2027P1"])
    outcome = await service.get_ink3_underlag(ctx, period)
    assert refusal(outcome) == (False, "TAX_DECL_INK3_PERIOD_NOT_SUPPORTED")
    assert outcome.details == {"beskattningsperiod": "2025P4", "supported": ["2026P4", "2027P1"]}
    assert (outcome.message_sv or "").startswith("INK3-underlaget finns för beskattningsperiod 2026P4, 2027P1.")

  async def test_only_an_enskild_firma_has_a_personnummer_and_an_unknown_form_masks(self, ctx: OperationContext, books: Books) -> None:
    for entity_type, expected in (("aktiebolag", False), ("enskild_firma", True)):
      await books.settings(entity_type=entity_type)
      assert await service.company_uses_personnummer(ctx) is expected
    unknown = OperationContext(session=ctx.session, company_id=uuid4(), user_id=ctx.user_id, log=ctx.log)
    assert await service.company_uses_personnummer(unknown) is True


class TestTheSruFiles:
  async def test_ink2_is_info_sru_and_blanketter_sru_in_iso_8859_1(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock]
  ) -> None:
    await books.settings(entity_type="aktiebolag")
    outcome = await service.get_ink2_sru_file(ctx, period)
    assert (outcome.data["filename"], outcome.data["contentType"]) == ("INK2_SRU_5566778899_2025.zip", "application/zip")
    made = files(outcome)
    assert list(made) == ["INFO.SRU", "BLANKETTER.SRU"]
    assert "Göteborg".encode("latin-1") in made["INFO.SRU"]

  async def test_a_character_outside_the_bmp_is_two_question_marks(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock]
  ) -> None:
    form = ink2()
    form["companyInfo"]["companyName"] = "Kaffe \U0001f600 AB"
    generators["INK2"].return_value = form
    await books.settings(entity_type="aktiebolag")
    assert b"#NAMN Kaffe ?? AB" in files(await service.get_ink2_sru_file(ctx, period))["BLANKETTER.SRU"]

  async def test_ne_keeps_the_personnummer_exact_since_the_file_is_the_filing(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock]
  ) -> None:
    await books.settings(entity_type="enskild_firma")
    assert PNR.encode() in files(await service.get_ne_sru_file(ctx, period))["INFO.SRU"]

  async def test_a_form_that_does_not_tie_to_the_books_is_refused_with_the_reason(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock]
  ) -> None:
    generators["INK2"].return_value, generators["NE"].return_value = ink2(blockers=(UNMAPPED,)), ne(blockers=(OUTSIDE,))
    await books.settings(entity_type="aktiebolag")
    outcome = await service.get_ink2_sru_file(ctx, period)
    assert (refusal(outcome), outcome.details) == ((False, "TAX_DECL_INK2_SRU_BLOCKED"), {"reason": UNMAPPED})
    await books.settings(entity_type="enskild_firma")
    outcome = await service.get_ne_sru_file(ctx, period)
    assert (refusal(outcome), outcome.details) == ((False, "TAX_DECL_NE_SRU_BLOCKED"), {"reason": OUTSIDE})

  async def test_a_number_that_does_not_fit_the_form_is_refused(
    self, ctx: OperationContext, books: Books, period: str, generators: dict[str, AsyncMock]
  ) -> None:
    generators["INK2"].return_value, generators["NE"].return_value = ink2("198003740118"), ne("5566778899")
    await books.settings(entity_type="aktiebolag")
    assert refusal(await service.get_ink2_sru_file(ctx, period)) == (False, "FILING_IDENTITY_REFUSED")
    await books.settings(entity_type="enskild_firma")
    assert refusal(await service.get_ne_sru_file(ctx, period)) == (False, "FILING_IDENTITY_REFUSED")


QUARTER = {"period_type": "quarterly", "year": 2026, "period": 1}


class TestTheVatReports:
  async def test_the_periodisk_sammanstallning_is_reconciled(self, ctx: OperationContext, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    generate = answer(monkeypatch, periodisk_sammanstallning, "generate_periodisk_sammanstallning", {"rows": []})
    reconcile = answer(monkeypatch, periodisk_sammanstallning, "reconcile_ps_against_vat_declaration", {"rows": [], "reconciliation": {}})
    outcome = await service.get_periodisk_sammanstallning(ctx, QUARTER)
    assert outcome.data == {"rows": [], "reconciliation": {}}
    generate.assert_awaited_once_with(books.session, books.company_id, "quarterly", 2026, 1)
    reconcile.assert_awaited_once_with(books.session, books.company_id, {"rows": []})

    generate.side_effect = RuntimeError("boom")
    assert refusal(await service.get_periodisk_sammanstallning(ctx, QUARTER)) == (False, "PS_REPORT_GENERATION_FAILED")

  async def test_the_eskd_file_of_the_declared_rutor(self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    rutor = {f"ruta{n:02d}": 0 for n in (*range(5, 9), *range(10, 13), *range(20, 25), *range(30, 33), *range(35, 43), 48, 49, 50, 60, 61, 62)}
    declared = {"rutor": {**rutor, "ruta49": 100}, "period": {"start": "2026-01-01", "end": "2026-03-31"}}
    answer(monkeypatch, vat_declaration, "calculate_vat_declaration", declared)
    made = (await service.get_vat_eskd_file(ctx, QUARTER)).data
    assert (made["filename"], made["contentType"]) == ("momsdeklaration-2026-01-01--2026-03-31.xml", "application/xml; charset=ISO-8859-1")
    assert b"<Period>202603</Period>" in made["bytes"]

  async def test_a_year_no_rakenskapsar_ends_in_is_the_callers_to_change(self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    error = coded_refusal("VAT_REPORT_FISCAL_YEAR_NOT_FOUND", "No fiscal year ends in 2031.")
    declare = answer(monkeypatch, vat_declaration, "calculate_vat_declaration", error)
    outcome = await service.get_vat_eskd_file(ctx, {"period_type": "yearly", "year": 2031, "period": 1})
    assert (refusal(outcome), outcome.message_en) == ((False, "VAT_REPORT_FISCAL_YEAR_NOT_FOUND"), "No fiscal year ends in 2031.")
    assert service.no_helarsmoms_period_failure(RuntimeError("boom")) is None

    declare.side_effect = RuntimeError("boom")
    assert refusal(await service.get_vat_eskd_file(ctx, QUARTER)) == (False, "VAT_REPORT_GENERATION_FAILED")


class TestTheYearEndReports:
  async def test_the_kassaflodesanalys_beside_last_years(self, ctx: OperationContext, period: str, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await service.get_kassaflodesanalys(ctx, period)
    assert (outcome.ok, outcome.data["statement"]["previous_status"]) == (True, "no_previous_period")
    failing = answer(monkeypatch, kassaflodesanalys, "generate_kassaflodesanalys_with_statement", CashFlowTaxAllocationError())
    assert refusal(await service.get_kassaflodesanalys(ctx, period)) == (False, "CASH_FLOW_TAX_ALLOCATION_REQUIRED")
    failing.side_effect = RuntimeError("boom")
    assert refusal(await service.get_kassaflodesanalys(ctx, period)) == (False, "REPORT_GENERATION_FAILED")

  async def test_the_bokslutsbilagor_name_people_by_their_labels(
    self, ctx: OperationContext, books: Books, period: str, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    generate = answer(monkeypatch, bokslutsbilagor, "generate_bokslutsbilagor", {"accounts": []})
    assert (await service.get_bokslutsbilagor(ctx, period)).data == {"accounts": []}
    assert generate.await_args is not None
    asked = generate.await_args.kwargs
    assert asked["user_id"] == books.user_id
    assert (await asked["resolve_user_labels"]([str(books.user_id)])).keys() == {str(books.user_id)}
    generate.side_effect = RuntimeError("boom")
    assert refusal(await service.get_bokslutsbilagor(ctx, period)) == (False, "REPORT_GENERATION_FAILED")

  async def test_the_behandlingshistorik_of_a_range_and_a_category(self, ctx: OperationContext, period: str, monkeypatch: pytest.MonkeyPatch) -> None:
    generate = answer(monkeypatch, behandlingshistorik, "generate_behandlingshistorik", {"total_events": 0})
    asked = {"period_id": period, "from_date": "2026-02-01", "to_date": "2026-02-28", "category": "bokforing"}
    assert (await service.get_behandlingshistorik(ctx, asked)).data == {"total_events": 0}
    assert (await service.get_behandlingshistorik(ctx, {"period_id": period})).ok
    given = [(c.kwargs["from_date"], c.kwargs["to_date"], c.kwargs["categories"]) for c in generate.await_args_list]
    assert given == [("2026-02-01", "2026-02-28", ["bokforing"]), (None, None, None)]

    outside = await service.get_behandlingshistorik(ctx, {"period_id": period, "to_date": "2027-01-01"})
    assert (refusal(outside), outside.message_sv) == (
      (False, "VALIDATION_ERROR"),
      "to_date måste ligga inom räkenskapsåret (2026-01-01: 2026-12-31).",
    )
    generate.side_effect = RuntimeError("boom")
    assert refusal(await service.get_behandlingshistorik(ctx, {"period_id": period})) == (False, "REPORT_GENERATION_FAILED")


class TestTheDimensionReports:
  @pytest_asyncio.fixture(autouse=True)
  async def sales(self, books: Books) -> None:
    await books.verifikat("2026-02-01", ("1930", 600, 0), ("3001", 0, 600), dimensions={"1": "NORR", "6": "P1"})
    await books.verifikat("2026-03-01", ("1930", 300, 0), ("3001", 0, 300), dimensions={"6": "P1"})

  async def test_the_pnl_of_a_window(self, ctx: OperationContext, period: str) -> None:
    outcome = await service.get_dimension_pnl(ctx, {"period_id": period, "dim_no": "6", "from_date": "2026-03-01"})
    assert (outcome.data["net_total"], outcome.data["period"]) == (300, {"start": "2026-03-01", "end": "2026-12-31"})
    refused = await service.get_dimension_pnl(ctx, {"period_id": period, "dim_no": "6", "from_date": "2025-12-31"})
    assert refusal(refused) == (False, "VALIDATION_ERROR")
    assert refusal(await service.get_dimension_pnl(ctx, {"period_id": period, "dim_no": "0"})) == (False, "REPORT_GENERATION_FAILED")

  async def test_the_cross_and_the_lines_behind_its_cells(self, ctx: OperationContext, period: str) -> None:
    asked = {"period_id": period, "dim_a": "1", "dim_b": "6"}
    assert (await service.get_dimension_cross(ctx, asked)).data["cells"] == [[600], [300]]
    windowed = {**asked, "account_from": "3000", "account_to": "3999", "to_date": "2026-02-28"}
    assert (await service.get_dimension_cross(ctx, windowed)).data["cells"] == [[600]]
    # Without a code, the untagged row.
    page = (await service.get_dimension_cross_lines(ctx, {**asked, "code_b": "P1"})).data
    assert [line["credit_amount"] for line in page["lines"]] == [300]
    [line] = page["lines"]
    after = {"after_date": line["entry_date"], "after_voucher": line["voucher_number"], "after_line": line["line_id"]}
    assert (await service.get_dimension_cross_lines(ctx, {**asked, "code_b": "P1", **after})).data["lines"] == []

  async def test_the_axes_the_window_and_the_cursor_are_checked(self, ctx: OperationContext, period: str) -> None:
    asked = {"period_id": period, "dim_a": "1", "dim_b": "6"}
    for wrong, message in (
      ({"dim_b": "1"}, "dim_a och dim_b måste vara två olika dimensioner."),
      ({"account_from": "3000"}, "account_from och account_to anges tillsammans."),
      ({"from_date": "2026-05-01", "to_date": "2026-04-01"}, "from_date får inte vara efter to_date."),
    ):
      for read in (service.get_dimension_cross, service.get_dimension_cross_lines):
        outcome = await read(ctx, {**asked, **wrong})
        assert (refusal(outcome), outcome.message_sv) == ((False, "VALIDATION_ERROR"), message)
    halfway = await service.get_dimension_cross_lines(ctx, {**asked, "after_voucher": 1})
    assert (halfway.code, halfway.message_sv) == ("VALIDATION_ERROR", "after_date, after_voucher och after_line anges tillsammans.")

  async def test_not_ready_and_a_failed_generation(self, ctx: OperationContext, period: str, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = {"period_id": period, "dim_a": "1", "dim_b": "6"}
    for name, read in (
      ("generate_dimension_cross", service.get_dimension_cross),
      ("fetch_dimension_cross_lines", service.get_dimension_cross_lines),
    ):
      failing = answer(monkeypatch, dimension_cross, name, dimension_cross.DimensionCrossNotReadyError())
      assert refusal(await read(ctx, asked)) == (False, "REPORT_NOT_READY")
      failing.side_effect = RuntimeError("boom")
      assert refusal(await read(ctx, asked)) == (False, "REPORT_GENERATION_FAILED")
