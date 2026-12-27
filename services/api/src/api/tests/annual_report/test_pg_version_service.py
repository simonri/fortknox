"""The frozen versions of an årsredovisning (src/lib/bokslut/arsredovisning/__tests__/version-service.test.ts), against Postgres.
TestTheDraft, TestTheFinalVersion and TestList are Fortknox's: they cover the SQL functions ported to version_service.py."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.annual_report.ixbrl.k2_mapper import ConceptAmount
from api.annual_report.version_service import annual_report_content_hash, create_annual_report_version, get_annual_report_version, list_annual_report_versions
from api.models.closing import AnnualReportVersion
from api.tests.annual_report.versions import LOCKED, ReportVersions, canonical_model
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, seed_company
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def versions(session: AsyncSession) -> ReportVersions:
  return ReportVersions(session, await seed_company(session))


async def create(versions: ReportVersions, model: Any, *, finalize: bool = False, user_id: UUID | None = None) -> Any:
  created = await create_annual_report_version(versions.session, user_id or versions.seeded.user_id, model, finalize=finalize)
  versions.session.expire_all()
  return created


async def count(versions: ReportVersions) -> int:
  return (
    await versions.session.scalar(select(func.count()).select_from(AnnualReportVersion).where(AnnualReportVersion.company_id == versions.seeded.company_id))
    or 0
  )


class TestContentHash:
  async def test_ignores_absent_form_only_fields_so_an_aktiebolag_report_hashes_exactly_as_before(self) -> None:
    base = canonical_model(UUID(int=1), UUID(int=2))
    forening = canonical_model(UUID(int=1), UUID(int=2))
    assert "member_disclosures" not in base["report"]["forvaltningsberattelse"]
    assert annual_report_content_hash(forening) == annual_report_content_hash(base)
    forening["report"]["forvaltningsberattelse"]["member_disclosures"] = {
      "member_count_change": "Oförändrat",
      "insatser_repayable_next_year": None,
      "forlagsinsatser_dividend_right": None,
      "forlagsinsatser_redeemable_two_years": None,
    }
    assert annual_report_content_hash(forening) != annual_report_content_hash(base)

  async def test_does_not_change_when_evidence_dates_are_overlaid_after_locking(self) -> None:
    unsigned, signed = (canonical_model(UUID(int=1), UUID(int=2), signed_at=at) for at in (None, "2026-03-01T10:00:00Z"))
    signed["ixbrl"]["faststallelseintyg"]["genererat_datum"] = "2026-08-01"
    assert annual_report_content_hash(signed) == annual_report_content_hash(unsigned)

  async def test_changes_when_signed_content_changes(self) -> None:
    original, changed = (canonical_model(UUID(int=1), UUID(int=2)) for _ in range(2))
    changed["report"]["signatures"][0]["name"] = "Bertil Andersson"
    assert annual_report_content_hash(changed) != annual_report_content_hash(original)

  async def test_an_amount_hashes_alike_whatever_its_decimals_and_the_order_of_the_keys(self) -> None:
    original, same = (canonical_model(UUID(int=1), UUID(int=2)) for _ in range(2))
    same["report"]["balansrakning"]["total_assets"] = Decimal("100.00")
    same["report"] = dict(reversed(same["report"].items()))
    assert annual_report_content_hash(same) == annual_report_content_hash(original)


class TestCreate:
  async def test_locks_the_digital_eligibility_decision_into_the_validation_snapshot(self, versions: ReportVersions) -> None:
    model = versions.model()
    created = await create(versions, model)
    stored = await get_annual_report_version(versions.session, versions.seeded.company_id, versions.seeded.fiscal_period_id, UUID(created["id"]))
    assert stored
    snapshot = stored.validation_summary
    assert (snapshot["digital_filing_eligible"], snapshot["digital_issues"], snapshot["disclosures"]) == (True, [], {})
    assert snapshot["profile"]["reporting_currency"] == "SEK"
    assert snapshot["eligibility"]["digital_filing_eligible"] is True

  async def test_refuses_to_snapshot_inconsistent_financial_statements(self, versions: ReportVersions) -> None:
    inconsistent = versions.model()
    rows = inconsistent["report"]["resultatrakning"]
    next(row for row in rows if row["label"] == "Årets resultat")["current"] = Decimal(21)
    with pytest.raises(ValueError, match="inconsistent financial statements"):
      await create(versions, inconsistent)
    assert await count(versions) == 0

  async def test_refuses_a_pdf_and_ixbrl_line_reclassification_with_unchanged_totals(self, versions: ReportVersions) -> None:
    inconsistent = versions.model()
    moved = {"Nettoomsattning": ConceptAmount(Decimal(0)), "OvrigaRorelseintakter": ConceptAmount(Decimal(20))}
    inconsistent["ixbrl"]["rr"] = {**inconsistent["ixbrl"]["rr"], **moved}
    with pytest.raises(ValueError, match="inconsistent financial statements"):
      await create(versions, inconsistent)
    assert await count(versions) == 0

  async def test_refuses_a_mutated_visible_balance_sheet_result_row(self, versions: ReportVersions) -> None:
    inconsistent = versions.model()
    rows = inconsistent["report"]["balansrakning"]["equity_liabilities"]
    next(row for row in rows if row["label"] == "Årets resultat")["current"] = Decimal(19)
    with pytest.raises(ValueError, match="inconsistent financial statements"):
      await create(versions, inconsistent)
    assert await count(versions) == 0


class TestTheDraft:
  async def test_stores_the_report_as_json_with_its_taxonomy(self, versions: ReportVersions) -> None:
    model = versions.model()
    created = await create(versions, model)
    assert (created["version_number"], created["status"], created["framework"], created["finalized_at"]) == (1, "draft", "k2", None)
    assert (created["taxonomy_version"], created["entry_point"]) == ("2024-09-12", "k2-ab-risbs-2024-09-12")
    assert created["content_hash"] == annual_report_content_hash(model)
    assert created["report_data"]["balansrakning"]["total_assets"] == 100
    assert created["ixbrl_data"]["rr"]["Nettoomsattning"] == {"current": 20, "previous": None}
    assert created["supersedes_version_id"] is None

  async def test_a_report_without_ixbrl_has_no_taxonomy(self, versions: ReportVersions) -> None:
    created = await create(versions, versions.model() | {"ixbrl": None})
    assert (created["taxonomy_version"], created["entry_point"], created["ixbrl_data"]) == (None, None, None)
    row = await versions.session.execute(text("SELECT ixbrl_data IS NULL FROM annual_report_versions WHERE id = :id"), {"id": created["id"]})
    assert row.scalar_one() is True

  async def test_the_same_content_is_the_same_version_and_other_content_the_next_one(self, versions: ReportVersions) -> None:
    first = await create(versions, versions.model())
    assert (await create(versions, versions.model()))["id"] == first["id"]
    changed = versions.model()
    changed["report"]["signatures"][0]["name"] = "Bertil Andersson"
    second = await create(versions, changed)
    assert (second["version_number"], second["supersedes_version_id"]) == (2, first["id"])
    assert await count(versions) == 2

  async def test_only_a_writer_creates_one_and_only_in_their_own_name(self, versions: ReportVersions) -> None:
    viewer = await insert_user(versions.session)
    await insert_company_member(versions.session, versions.seeded.company_id, viewer, "viewer")
    async with as_user(versions.session, viewer, versions.seeded.company_id):
      with pytest.raises(RuntimeError, match='row-level security policy for table "annual_report_versions"'):
        await create(versions, versions.model(), user_id=viewer)
      with pytest.raises(RuntimeError, match="Annual report version user must match authenticated user"):
        await create(versions, versions.model())
    assert await count(versions) == 0


class TestTheFinalVersion:
  async def test_locks_the_report_and_binds_the_roster_to_it(self, versions: ReportVersions) -> None:
    await versions.slot(None)
    await versions.slot(None, "VD", "Karin Olsson")
    await versions.confirm_roster()
    created = await create(versions, versions.model(), finalize=True)
    assert (created["status"], created["finalized_by"]) == ("ready_for_signature", str(versions.seeded.user_id))
    assert created["finalized_at"]
    assert [tuple(slot)[:4] for slot in await versions.slots()] == [
      (1, "Styrelseledamot", "Anna Andersson", "pending"),
      (1, "VD", "Karin Olsson", "pending"),
    ]

  async def test_a_draft_of_the_same_content_becomes_the_final_version(self, versions: ReportVersions) -> None:
    await versions.slot(await versions.add(), "VD", "Olle Olsson")
    draft = await create(versions, versions.model())
    await versions.slot(None)
    await versions.confirm_roster()
    final = await create(versions, versions.model(), finalize=True)
    assert (final["id"], final["status"]) == (draft["id"], "ready_for_signature")
    # Locked again: the version keeps the slots it has.
    again = await create(versions, versions.model(), finalize=True)
    assert (again["id"], again["finalized_at"]) == (final["id"], final["finalized_at"])
    assert [slot.signer_name for slot in await versions.slots() if slot.version_number == 2] == ["Anna Andersson"]

  async def test_a_new_lock_supersedes_the_one_before_and_asks_its_signers_again(self, versions: ReportVersions) -> None:
    oldest = await versions.add(number=1, status="superseded")
    await versions.slot(oldest, "VD", "Olle Olsson")
    previous = await versions.add(number=2)
    # Signed, declined and twice over: each signer is asked once.
    await versions.slot(previous, signed="paper_original")
    await versions.slot(previous, "styrelseledamot", " anna andersson ", created_at=LOCKED - timedelta(days=1))
    await versions.slot(previous, "VD", "Karin Olsson", status="declined")
    await versions.confirm_roster()
    created = await create(versions, versions.model(), finalize=True)
    assert (created["version_number"], created["supersedes_version_id"]) == (3, str(previous))
    assert [tuple(slot)[:4] for slot in await versions.slots() if slot.version_number == 3] == [
      (3, "Styrelseledamot", "Anna Andersson", "pending"),
      (3, "VD", "Karin Olsson", "pending"),
    ]
    listed = await list_annual_report_versions(versions.session, versions.seeded.company_id, versions.seeded.fiscal_period_id)
    assert [(version["version_number"], version["status"]) for version in listed] == [(3, "ready_for_signature"), (2, "superseded"), (1, "superseded")]

  async def test_needs_a_signer(self, versions: ReportVersions) -> None:
    await versions.confirm_roster()
    with pytest.raises(RuntimeError, match="Failed to create annual report version: Annual report version requires at least one signer slot"):
      await create(versions, versions.model(), finalize=True)
    # Nothing is left of the attempt.
    assert await count(versions) == 0

  async def test_needs_the_roster_confirmed_since_its_last_change(self, versions: ReportVersions) -> None:
    await versions.confirm_roster()
    await versions.slot(None)
    with pytest.raises(RuntimeError, match="signer roster must be confirmed"):
      await create(versions, versions.model(), finalize=True)
    # Confirmed anew: the model read before that states another confirmation.
    await versions.session.execute(text("UPDATE annual_report_profiles SET signer_roster_confirmed_at = :at"), {"at": datetime(2026, 2, 28, tzinfo=UTC)})
    with pytest.raises(RuntimeError, match="signer roster must be confirmed"):
      await create(versions, versions.model(), finalize=True)
    assert await count(versions) == 0

  async def test_needs_a_green_validation_of_the_signing_stage(self, versions: ReportVersions) -> None:
    await versions.slot(None)
    await versions.confirm_roster()
    with pytest.raises(ValueError, match="blocking validation errors"):
      await create(versions, versions.model(ok=False), finalize=True)
    with pytest.raises(RuntimeError, match="requires a complete server validation snapshot"):
      await create(versions, versions.model(stage="draft"), finalize=True)
    other = versions.model()
    other["profile"]["company_id"] = str(uuid4())
    with pytest.raises(RuntimeError, match="requires a complete server validation snapshot"):
      await create(versions, other, finalize=True)
    other = versions.model()
    other["report"]["fiscal_period"]["id"] = str(uuid4())
    with pytest.raises(RuntimeError, match="does not match its company framework or fiscal period"):
      await create(versions, other, finalize=True)
    assert await count(versions) == 0


class TestList:
  async def test_states_the_intyg_signer_and_whether_the_version_may_be_filed(self, versions: ReportVersions) -> None:
    await versions.add(number=1)
    changed = versions.model()
    await create(versions, changed)
    newest, oldest = await list_annual_report_versions(versions.session, versions.seeded.company_id, versions.seeded.fiscal_period_id)
    assert (newest["version_number"], newest["digital_filing_eligible"]) == (2, True)
    assert newest["certificate_signer"] == {"first_name": "Anna", "last_name": "Andersson", "role": "Styrelseledamot"}
    assert (oldest["version_number"], oldest["digital_filing_eligible"], oldest["certificate_signer"]) == (1, False, None)
    assert "report_data" not in newest

  async def test_shows_no_version_of_another_company(self, versions: ReportVersions) -> None:
    await versions.add()
    other = await seed_company(versions.session)
    assert await list_annual_report_versions(versions.session, other.company_id, versions.seeded.fiscal_period_id) == []
