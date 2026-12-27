"""api.annual_report.model.build_canonical_annual_report over a company's settings, years, profile, roster and employees in Postgres
(report_company.py plants the trial balances). How the parts work together is Accounted's model.ts; its ledger tests
(test_pg_annual_report_ledger.py) wait for other modules."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.annual_report import model as closing_model
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.closing import service as closing
from api.common.port_stub import PortStub
from api.models.closing import AnnualReportProfile, ArsredovisningSignatureRequest
from api.models.corporate import ShareRegisterEvent
from api.tests.annual_report.conftest import SetFlags
from api.tests.annual_report.report_company import ReportCompany, make_report_company
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS
from api.tests.fixtures.pg import scalar
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEARS = {"2024": ("2024-01-01", "2024-12-31"), "2025": ("2025-01-01", "2025-12-31")}


async def company_with_books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str = "k2", **options: Any) -> ReportCompany:
  company = await make_report_company(session, monkeypatch, framework, years=YEARS, **options)
  company.plant_pairs({"2025": CURRENT, "2024": PREVIOUS})
  await company.set_framework(framework)
  return company


async def canonical(company: ReportCompany, **options: Any) -> Any:
  company.session.expire_all()
  return await closing.build_canonical_annual_report(company.session, company.company_id, str(company.periods["2025"]), **{"include_ixbrl": False, **options})


def codes(model: Any) -> list[str]:
  return [issue["code"] for issue in model["validation"]["issues"]]


class TestTheModel:
  async def test_carries_the_report_its_scope_and_when_it_was_made(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    model = await canonical(company, generated_at="2026-02-01T10:00:00.000Z")
    assert (model["schema_version"], model["generated_at"]) == ("1.0", "2026-02-01T10:00:00.000Z")
    assert (model["company_id"], model["fiscal_period_id"], model["entity_type"]) == (str(company.company_id), str(company.periods["2025"]), "aktiebolag")
    assert (model["framework_source"], model["framework_confirmed"], model["ixbrl"]) == ("election", True, None)
    assert model["profile"]["id"] is None
    assert model["disclosures"] == {
      "long_term_debt_over_five_years_confirmed": False,
      "securities_pledged_confirmed": False,
      "contingent_liabilities_confirmed": False,
      "parent_company_confirmed": False,
      "agm_disposition_outcome": None,
      "agm_disposition_decision": None,
    }
    assert model["report"]["balansrakning"]["total_assets"] == 380_000
    assert "k3_disclosures" not in model["report"]
    assert "k3_release" not in model["report"]

  async def test_an_unknown_fiscal_period_is_not_found(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    with pytest.raises(LookupError, match="not found"):
      await closing.build_canonical_annual_report(session, company.company_id, str(uuid4()))

  async def test_a_company_default_is_not_a_confirmed_framework(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    await company.set_framework("k2", source="company_default")
    assert (await canonical(company))["framework_confirmed"] is False

  async def test_the_roster_signs_the_report_without_those_who_declined(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    owner = {"company_id": company.company_id, "user_id": company.user_id, "fiscal_period_id": company.periods["2025"]}
    session.add(ArsredovisningSignatureRequest(**owner, role="Styrelseledamot", signer_name="Karl Karlsson", status="declined"))
    await session.flush()
    assert (await canonical(company))["report"]["signatures"] == []
    session.add(ArsredovisningSignatureRequest(**owner, role="Styrelseledamot", signer_name="Karin Olsson", status="pending"))
    await session.flush()
    assert (await canonical(company))["report"]["signatures"] == [{"role": "Styrelseledamot", "name": "Karin Olsson", "signed_at": None}]


class TestTheScope:
  async def test_both_years_manual_medelantal_decides_the_size(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    # ÅRL 1 kap. 3 §: a större företag exceeds two of three limits in both years.
    big = [{**row, "closing_debit": row["closing_debit"] * 1000, "closing_credit": row["closing_credit"] * 1000} for row in CURRENT.full]
    pre = [{**row, "closing_debit": row["closing_debit"] * 1000, "closing_credit": row["closing_credit"] * 1000} for row in CURRENT.pre_closing]
    company.plant_pairs({"2025": TrialBalancePair(big, pre), "2024": PREVIOUS})
    seen: list[Any] = []
    original = closing_model.evaluate_annual_report_eligibility

    def watched(**given: Any) -> Any:
      seen.append(given["metrics"])
      return original(**given)

    monkeypatch.setattr(closing_model, "evaluate_annual_report_eligibility", watched)
    await company.write_narrative("2025", medelantal_anstallda_override=60)
    await company.write_narrative("2024", medelantal_anstallda_override=55)
    await canonical(company)
    (metrics,) = seen
    assert (metrics["current"]["employees"], metrics["previous"]["employees"]) == (60, 55)
    assert metrics["current"]["balance_sheet_total"] == 380_000_000

  async def test_the_stage_decides_what_is_an_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    draft, signing = await canonical(company), await canonical(company, stage="signing")
    assert (draft["validation"]["stage"], signing["validation"]["stage"]) == ("draft", "signing")
    assert signing["validation"]["error_count"] > draft["validation"]["error_count"]


class TestTheAktiebok:
  @staticmethod
  async def _register(company: ReportCompany) -> None:
    owner = {"c": company.company_id, "u": company.user_id}
    party_id = await scalar(company.session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Karl') RETURNING id", **owner)
    class_id = await scalar(company.session, "INSERT INTO share_classes (company_id, code) VALUES (:c, 'A') RETURNING id", c=company.company_id)
    company.session.add(
      ShareRegisterEvent(
        company_id=company.company_id,
        event_date=date(2020, 1, 10),
        kind="bildande",
        share_class_id=class_id,
        to_party_id=party_id,
        range_start=1,
        range_end=500,
        created_by=company.user_id,
      )
    )
    await company.session.flush()

  async def test_a_company_that_keeps_no_aktiebok_here_has_nothing_to_reconcile(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "AR-SHARE-COUNT-REGISTER-MISMATCH" not in codes(await canonical(await company_with_books(session, monkeypatch)))

  async def test_a_kept_aktiebok_is_reconciled_by_the_corporate_module(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch)
    await self._register(company)
    with pytest.raises(PortStub, match="loadShareCapitalReconciliation"):
      await canonical(company)

    async def reconciled(*_args: Any) -> Any:
      return {"status": "mismatch", "register_shares": 500, "settings_shares": 250, "aktiekapital": Decimal(25_000), "kvotvarde": Decimal(100)}

    monkeypatch.setattr("api.corporate.service.load_share_capital_reconciliation", reconciled)
    assert "AR-SHARE-COUNT-REGISTER-MISMATCH" in codes(await canonical(company))

  async def test_a_form_without_an_aktiebok_never_reads_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_args: Any) -> None:
      raise AssertionError("an ekonomisk förening keeps no aktiebok")

    monkeypatch.setattr("api.corporate.service.load_share_capital_reconciliation", never)
    await canonical(await company_with_books(session, monkeypatch, entity_type="ekonomisk_forening"))


class TestK3:
  async def test_applies_the_matrix_and_withholds_the_kassaflodesanalys_of_a_mindre_foretag(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, set_flags: SetFlags
  ) -> None:
    company = await company_with_books(session, monkeypatch, "k3")
    await company.write_narrative("2025", disclosure_answers={"fb.externa_faktorer": {"applies": True, "text": "Höjda räntor."}})
    owner = {"company_id": company.company_id, "user_id": company.user_id, "fiscal_period_id": company.periods["2025"]}
    session.add(AnnualReportProfile(**owner, previous_year_framework="k3"))
    await session.flush()
    report = (await canonical(company))["report"]
    assert (report["k3_release"], report["k3_first_year"]) == ("review_draft", "not_first")
    assert [section["text"] for section in report["k3_forvaltningsberattelse"]] == ["Höjda räntor."]
    assert report["k3_disclosures"]
    assert [note["number"] for note in report["noter"]] == list(range(1, len(report["noter"]) + 1))
    assert "kassaflodesanalys" not in report
    assert report["kassaflodesanalys_omission"]["withheld"] is True
    set_flags(k3="true")
    assert (await canonical(company))["report"]["k3_release"] == "final"

  async def test_the_profile_is_asked_when_the_previous_framework_is_only_a_default(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_books(session, monkeypatch, "k3")
    await company.set_framework("k2", source="company_default", year="2024")
    assert (await canonical(company))["report"]["k3_first_year"] == "unknown"
    await company.set_framework("k2", source="election", year="2024")
    assert (await canonical(company))["report"]["k3_first_year"] == "after_k2"


class TestTheIxbrlInput:
  @pytest.fixture
  def built(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What the iXBRL input was built from; `mapping` in the first entry replaces the statements it answers with."""
    calls: list[dict[str, Any]] = []

    async def build_ixbrl_input(_session: Any, _company_id: Any, _fiscal_period_id: str, **options: Any) -> Any:
      calls.append(options)
      mapping = map_trial_balances_to_k2(CURRENT, PREVIOUS)
      return {"rr": mapping.rr, "br": mapping.br, "totals": mapping.totals, "warnings": []}

    monkeypatch.setattr(closing, "build_ixbrl_input", build_ixbrl_input)
    return calls

  async def test_is_built_from_the_very_report_roster_and_profile_of_the_model(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, built: list[dict[str, Any]]
  ) -> None:
    company = await company_with_books(session, monkeypatch)
    signer: Any = {"name": "Karl Karlsson", "role": "Styrelseledamot"}
    model = await canonical(company, include_ixbrl=True, undertecknare=signer, proposed_dividend=Decimal(5), today_iso="2026-02-01")
    (options,) = built
    assert options["report"].data is model["report"]
    assert options["profile"] is model["profile"]
    assert options["signature_requests"] == []
    assert (options["undertecknare"], options["proposed_dividend"], options["today_iso"]) == (signer, Decimal(5), "2026-02-01")
    assert model["ixbrl"]["warnings"] == []
    assert "AR-IXBRL-STATEMENT-MISMATCH" not in codes(model)

  async def test_statements_that_differ_from_the_printed_ones_fail_the_validation(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, built: list[dict[str, Any]]
  ) -> None:
    company = await company_with_books(session, monkeypatch)
    # The books do not balance either, which the check of the printed statements says once.
    unbalanced = {"closing_debit": Decimal(5), "closing_credit": Decimal(0), "account_number": "1940", "account_name": "Övriga bankkonton"}
    company.plant_pairs({"2025": TrialBalancePair([*CURRENT.full, unbalanced], [*CURRENT.pre_closing, unbalanced]), "2024": PREVIOUS})
    before = await canonical(company)

    async def other_statements(*_args: Any, **_options: Any) -> Any:
      mapping = map_trial_balances_to_k2(CURRENT, PREVIOUS)
      rr = {**mapping.rr, "Nettoomsattning": replace(mapping.rr["Nettoomsattning"], current=Decimal(1))}
      assert isinstance(rr["Nettoomsattning"], ConceptAmount)
      return {"rr": rr, "br": mapping.br, "totals": mapping.totals, "warnings": []}

    monkeypatch.setattr(closing, "build_ixbrl_input", other_statements)
    after = await canonical(company, include_ixbrl=True)
    found = codes(after).count("AR-IXBRL-STATEMENT-MISMATCH")
    assert found >= 1
    assert after["validation"]["ok"] is False
    assert after["validation"]["error_count"] == before["validation"]["error_count"] + found
    # Only the comparison is added.
    assert codes(before).count("AR-BALANCE-MISMATCH") == codes(after).count("AR-BALANCE-MISMATCH") == 1
    assert len(codes(after)) == len(codes(before)) + found

  async def test_k3_gets_one_only_while_its_document_is_switched_on(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, built: list[dict[str, Any]], set_flags: SetFlags
  ) -> None:
    company = await company_with_books(session, monkeypatch, "k3")
    assert (await canonical(company, include_ixbrl=True))["ixbrl"] is None
    assert built == []
    set_flags(k3="true", k3_ixbrl="true")
    assert (await canonical(company, include_ixbrl=True))["ixbrl"] is not None
