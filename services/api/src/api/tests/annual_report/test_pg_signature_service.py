"""The signer slots of an årsredovisning (src/lib/bokslut/arsredovisning/signature-service.ts) and a locked version's iXBRL input
with what is recorded after the lock put on top (src/lib/bokslut/arsredovisning/__tests__/version-ixbrl.test.ts), against Postgres.

A version freezes its iXBRL input, but the signatures and the årsstämma of the filed document are only known after the lock. Both
must reach the file, the intyg must carry today's date, and the warnings frozen at the lock about them must go once they are in."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.annual_report import repository, version_ixbrl
from api.annual_report.ixbrl.input_warnings import AGM_DATE_MISSING_WARNING, AGM_DECISION_MISSING_WARNING, NO_SIGNERS_WARNING, NOT_ALL_SIGNED_WARNING
from api.annual_report.signature_service import Pateckning, create_signature_request, list_signature_requests, mark_signature_signed
from api.annual_report.version_ixbrl import overlay_faststallelseintyg, overlay_version_signatures
from api.closing import service as closing
from api.models.closing import AnnualReportProfile, AnnualReportVersion, ArsredovisningNarrative, ArsredovisningSignatureRequest
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOCKED = datetime(2026, 2, 19, 10, tzinfo=UTC)
FROZEN_WARNING = "Annan varning."


def frozen_input(*warnings: str) -> dict[str, Any]:
  """The parts of a frozen input (ixbrl/__tests__/fixtures.ts makeInput) that are put on top of."""
  return {
    "underskrifter": {
      "ort": "Sundsvall",
      "dateringsdatum": "2026-02-20",
      "signers": [{"first_name": "Karl", "last_name": "Karlsson", "role": "Styrelseledamot", "signed_date": "2026-02-20"}],
      "har_vd": True,
    },
    "faststallelseintyg": {
      "arsstamma_datum": "2026-03-15",
      "resultatdisposition_outcome": "proposal_approved",
      "resultatdisposition_decision": None,
      "signer_first_name": "Karl",
      "signer_last_name": "Karlsson",
      "signer_role": "Styrelseledamot",
      "genererat_datum": "2026-02-25",
    },
    "warnings": list(warnings),
  }


def slot(name: str, role: str, signed_at: str | None) -> dict[str, Any]:
  return {"signer_name": name, "role": role, "signed_at": signed_at}


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


class Report:
  """The company's versions and signer slots."""

  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded, self.versions = session, seeded, 0
    self.owner = {"company_id": seeded.company_id, "user_id": seeded.user_id, "fiscal_period_id": seeded.fiscal_period_id}

  async def lock(self, *, status: str = "ready_for_signature", ixbrl: dict[str, Any] | None = None) -> UUID:
    version_id, self.versions = uuid4(), self.versions + 1
    version = AnnualReportVersion(
      id=version_id,
      **self.owner,
      version_number=self.versions,
      schema_version="1.0",
      framework="k2",
      status=status,
      report_data={},
      **({"ixbrl_data": ixbrl} if ixbrl else {}),
      content_hash=f"{self.versions:064}",
      finalized_at=LOCKED,
    )
    self.session.add(version)
    await self.session.flush()
    return version_id

  async def bind(self, version_id: UUID | None, *names: str, role: str = "Styrelseledamot", at: datetime = LOCKED) -> list[UUID]:
    ids = [uuid4() for _ in names]
    for index, (slot_id, name) in enumerate(zip(ids, names, strict=True)):
      created_at = at + timedelta(minutes=index)
      self.session.add(
        ArsredovisningSignatureRequest(
          id=slot_id, **self.owner, annual_report_version_id=version_id, role=role, signer_name=name, status="pending", created_at=created_at
        )
      )
    await self.session.flush()
    return ids

  async def sign(self, slot_id: UUID, version_id: UUID, at: datetime, pateckning: Pateckning | None = None, **fields: Any) -> Any:
    return await mark_signature_signed(
      self.session,
      self.seeded.company_id,
      slot_id,
      fiscal_period_id=self.seeded.fiscal_period_id,
      annual_report_version_id=version_id,
      signing_method="paper_original",
      evidence_reference="archive:1",
      evidence_recorded_by=self.seeded.user_id,
      signed_at=at,
      pateckning=pateckning,
      **fields,
    )

  async def names(self) -> list[str]:
    self.session.expire_all()
    return [row["signer_name"] for row in await list_signature_requests(self.session, self.seeded.company_id, self.seeded.fiscal_period_id)]

  async def input(self, version_id: UUID) -> Any:
    self.session.expire_all()
    return await closing.get_version_ixbrl_input(self.session, self.seeded.company_id, str(self.seeded.fiscal_period_id), str(version_id))


@pytest.fixture
def report(session: AsyncSession, seeded: Seeded) -> Report:
  return Report(session, seeded)


class TestListSignatureRequests:
  async def test_shows_the_roster_being_prepared_before_any_locked_version(self, report: Report) -> None:
    await report.bind(await report.lock(), "Erik", "Sara", at=LOCKED + timedelta(days=1))
    await report.bind(None, "Karl", "Karin")
    assert await report.names() == ["Karl", "Karin"]

  async def test_shows_the_version_whose_slots_were_created_last_otherwise(self, report: Report) -> None:
    first = await report.lock()
    await report.bind(first, "Karl")
    await report.bind(await report.lock(), "Erik", "Sara", at=LOCKED + timedelta(days=1))
    # Declined before any version was locked: no longer part of a roster.
    (declined,) = await report.bind(None, "Olle")
    await report.session.execute(text("UPDATE arsredovisning_signature_requests SET status = 'declined' WHERE id = :id"), {"id": declined})
    assert await report.names() == ["Erik", "Sara"]

  async def test_is_empty_without_slots_and_never_another_companys(self, report: Report) -> None:
    other = await seed_company(report.session)
    await Report(report.session, other).bind(None, "Annan")
    assert await report.names() == []

  async def test_leaves_the_signature_evidence_out(self, report: Report) -> None:
    await report.bind(None, "Karl")
    (row,) = await closing.list_signature_requests(report.session, report.seeded.company_id, str(report.seeded.fiscal_period_id))
    assert not {"bankid_signature_data", "signer_personnummer_hash", "evidence_recorded_by"} & row.keys()
    assert row["status"] == "pending"


class TestSigning:
  async def test_creates_a_pending_slot(self, report: Report) -> None:
    seeded = report.seeded
    row = await create_signature_request(
      report.session, seeded.company_id, seeded.user_id, seeded.fiscal_period_id, role="Styrelseledamot", signer_name="Karl Karlsson"
    )
    assert (row["signer_name"], row["status"], row["annual_report_version_id"], row["signed_at"]) == ("Karl Karlsson", "pending", None, None)
    assert await report.names() == ["Karl Karlsson"]

  async def test_signs_a_slot_of_the_version_with_its_evidence(self, report: Report) -> None:
    version_id = await report.lock()
    (slot_id,) = await report.bind(version_id, "Rita Revisor", role="Auktoriserad revisor")
    row = await report.sign(slot_id, version_id, LOCKED + timedelta(days=1), Pateckning("unmodified", "Revisionsbyrån AB"))
    assert (row["status"], row["annual_report_version_id"], row["signing_method"]) == ("signed", str(version_id), "paper_original")
    assert row["signed_at"].startswith("2026-02-20T10:00:00")
    assert (row["evidence_reference"], row["evidence_recorded_by"]) == ("archive:1", str(report.seeded.user_id))
    assert (row["pateckning_opinion"], row["pateckning_firm_name"]) == ("unmodified", "Revisionsbyrån AB")
    assert row["evidence_recorded_at"]

  async def test_binds_an_unbound_slot_to_the_version_it_signs(self, report: Report) -> None:
    version_id = await report.lock()
    (slot_id,) = await report.bind(None, "Karl Karlsson")
    assert (await report.sign(slot_id, version_id, LOCKED))["annual_report_version_id"] == str(version_id)

  async def test_refuses_a_slot_that_is_signed_or_belongs_to_another_version(self, report: Report) -> None:
    version_id, other_version = await report.lock(), await report.lock()
    first, second = await report.bind(version_id, "Karl", "Karin")
    await report.sign(first, version_id, LOCKED)
    for slot_id, signed_for in ((first, version_id), (second, other_version)):
      with pytest.raises(RuntimeError, match="Failed to mark signature signed: the slot is not pending"):
        await report.sign(slot_id, signed_for, LOCKED)

  async def test_refuses_a_date_before_the_version_was_locked(self, report: Report) -> None:
    version_id = await report.lock()
    (slot_id,) = await report.bind(version_id, "Karl")
    with pytest.raises(RuntimeError, match=r"Failed to mark signature signed: .*Signature date must be between"):
      await report.sign(slot_id, version_id, LOCKED - timedelta(days=1))
    # The refusal leaves the session usable and the slot unsigned.
    assert await report.names() == ["Karl"]


class TestGetVersionIxbrlInput:
  async def _record_agm(self, report: Report) -> None:
    report.session.add(ArsredovisningNarrative(**report.owner, agm_date=date(2026, 10, 23), agm_disposition_outcome="proposal_approved"))
    await report.session.flush()

  async def _signed(self, report: Report, version_id: UUID, *slots: tuple[str, str, datetime, Pateckning | None]) -> None:
    ids = [(await report.bind(version_id, slot[0], role=slot[1], at=LOCKED + timedelta(hours=index)))[0] for index, slot in enumerate(slots)]
    # The last signature signs the version.
    for slot_id, (_, _, at, pateckning) in zip(ids, slots, strict=True):
      await report.sign(slot_id, version_id, at, pateckning)

  async def test_renders_a_signed_version_with_its_signatures_the_agm_and_no_stale_lock_warnings(self, report: Report) -> None:
    frozen = frozen_input(NOT_ALL_SIGNED_WARNING, AGM_DATE_MISSING_WARNING)
    frozen["faststallelseintyg"]["arsstamma_datum"] = None
    version_id = await report.lock(ixbrl=frozen)
    midnight = datetime(2026, 10, 22, 22, 2, 16, tzinfo=UTC)
    await self._signed(report, version_id, ("Erik Solkatt", "Styrelseordförande", midnight, None), ("Sara Solkatt", "Verkställande direktör", midnight, None))
    await self._record_agm(report)

    ixbrl = await report.input(version_id)

    assert [signer["signed_date"] for signer in ixbrl["underskrifter"]["signers"]] == ["2026-10-23", "2026-10-23"]
    assert ixbrl["underskrifter"]["dateringsdatum"] == "2026-10-23"
    assert ixbrl["underskrifter"]["ort"] == "Sundsvall"
    assert ixbrl["faststallelseintyg"]["arsstamma_datum"] == "2026-10-23"
    assert ixbrl["warnings"] == []
    # The version itself stays as it was locked.
    assert await repository.version(report.session, report.seeded.company_id, report.seeded.fiscal_period_id, version_id)
    row = (await report.session.execute(text("SELECT ixbrl_data FROM annual_report_versions WHERE id = :id"), {"id": version_id})).scalar_one()
    assert row == frozen

  async def test_keeps_the_not_signed_yet_warning_on_a_version_still_waiting_for_signatures(self, report: Report) -> None:
    version_id = await report.lock(ixbrl=frozen_input(NOT_ALL_SIGNED_WARNING))
    first, _ = await report.bind(version_id, "Erik Solkatt", "Sara Solkatt")
    await report.sign(first, version_id, LOCKED + timedelta(days=1))
    ixbrl = await report.input(version_id)
    assert ixbrl["warnings"] == [NOT_ALL_SIGNED_WARNING]
    assert [signer["signed_date"] for signer in ixbrl["underskrifter"]["signers"]] == ["2026-02-20", None]

  async def test_is_none_for_a_version_that_is_missing_or_has_no_ixbrl(self, report: Report) -> None:
    assert await report.input(uuid4()) is None
    assert await report.input(await report.lock()) is None

  async def test_splits_the_revisor_off_the_board_and_renders_the_pateckning_frozen_on_the_signed_slot(self, report: Report) -> None:
    version_id = await report.lock(ixbrl=frozen_input())
    await self._signed(
      report,
      version_id,
      ("Karl Karlsson", "Styrelseledamot", datetime(2026, 2, 20, 10, tzinfo=UTC), None),
      ("Rita Revisor", "Huvudansvarig revisor", datetime(2026, 2, 24, 10, tzinfo=UTC), Pateckning("unmodified", "Revisionsbyrån AB")),
    )
    # The profile was edited after the påteckning: the version does not follow.
    report.session.add(AnnualReportProfile(**report.owner, auditor_report_required=True, auditor_firm_name="Annan byrå AB", auditor_opinion="avstyrkt_br"))
    await report.session.flush()

    ixbrl = await report.input(version_id)

    assert [signer["last_name"] for signer in ixbrl["underskrifter"]["signers"]] == ["Karlsson"]
    assert ixbrl["underskrifter"]["dateringsdatum"] == "2026-02-20"
    assert ixbrl["revisorspateckning"] == {
      "required": True,
      "revisionsbolag": "Revisionsbyrån AB",
      "opinion": "unmodified",
      "revisorer": [{"first_name": "Rita", "last_name": "Revisor", "titel": "Huvudansvarig revisor", "huvudansvarig": True, "signed_date": "2026-02-24"}],
    }

  async def test_reads_the_profile_while_the_revisor_slot_is_still_pending(self, report: Report) -> None:
    version_id = await report.lock(ixbrl=frozen_input())
    (board,) = await report.bind(version_id, "Karl Karlsson")
    await report.sign(board, version_id, LOCKED + timedelta(days=1))
    await report.bind(version_id, "Rita Revisor", role="Godkänd revisor", at=LOCKED + timedelta(hours=1))
    report.session.add(AnnualReportProfile(**report.owner, auditor_report_required=True, auditor_opinion="modified"))
    await report.session.flush()
    pateckning = (await report.input(version_id))["revisorspateckning"]
    assert (pateckning["required"], pateckning["revisionsbolag"], pateckning["opinion"]) == (True, None, "modified")

  async def test_takes_nothing_from_the_profile_for_a_version_without_a_revisor_slot(self, report: Report) -> None:
    version_id = await report.lock(ixbrl=frozen_input())
    await self._signed(report, version_id, ("Karl Karlsson", "Styrelseledamot", LOCKED + timedelta(days=1), None))
    report.session.add(AnnualReportProfile(**report.owner, auditor_report_required=False, auditor_firm_name="Revisionsbyrån AB", auditor_opinion="unmodified"))
    await report.session.flush()
    assert (await report.input(version_id))["revisorspateckning"] is None


class TestOverlayVersionSignatures:
  async def test_dates_the_report_by_the_earliest_signature_and_detects_a_vd(self) -> None:
    ixbrl = frozen_input()
    rows = [slot("Karl Karlsson", "Styrelseordförande", "2026-02-21T11:00:00Z"), slot("Karin Olsson", "VD", "2026-02-20T11:00:00Z")]
    overlay_version_signatures(ixbrl, rows, complete=True)
    assert ixbrl["underskrifter"]["dateringsdatum"] == "2026-02-20"
    assert ixbrl["underskrifter"]["har_vd"] is True
    assert [signer["signed_date"] for signer in ixbrl["underskrifter"]["signers"]] == ["2026-02-21", "2026-02-20"]

  @pytest.mark.parametrize(
    ("role", "has_vd"), [("vd", True), ("Extern Verkställande Direktör", True), ("Vice VD", False), ("vd\n", False), ("Styrelseledamot", False)]
  )
  async def test_reads_the_vd_from_the_role(self, role: str, has_vd: bool) -> None:
    ixbrl = frozen_input()
    overlay_version_signatures(ixbrl, [slot("Karin Olsson", role, None)], complete=False)
    assert ixbrl["underskrifter"]["har_vd"] is has_vd

  async def test_dates_a_signature_given_just_after_midnight_by_the_swedish_day_not_the_utc_one(self) -> None:
    ixbrl = frozen_input()
    overlay_version_signatures(ixbrl, [slot("Karl Karlsson", "Styrelseledamot", "2026-10-22T22:02:16.001+00:00")], complete=True)
    assert ixbrl["underskrifter"]["signers"][0]["signed_date"] == "2026-10-23"
    assert ixbrl["underskrifter"]["dateringsdatum"] == "2026-10-23"

  async def test_drops_the_not_signed_yet_warnings_frozen_at_the_lock_only_once_the_version_is_signed(self) -> None:
    rows = [slot("Karl Karlsson", "Styrelseledamot", "2026-02-21T11:00:00Z")]
    signed, partly = (frozen_input(NOT_ALL_SIGNED_WARNING, NO_SIGNERS_WARNING, FROZEN_WARNING) for _ in range(2))
    overlay_version_signatures(signed, rows, complete=True)
    assert signed["warnings"] == [FROZEN_WARNING]
    overlay_version_signatures(partly, rows, complete=False)
    assert partly["warnings"] == [NOT_ALL_SIGNED_WARNING, NO_SIGNERS_WARNING, FROZEN_WARNING]


class TestOverlayFaststallelseintyg:
  async def _overlay(self, session: AsyncSession, seeded: Seeded, ixbrl: dict[str, Any]) -> dict[str, Any]:
    await overlay_faststallelseintyg(session, seeded.company_id, seeded.fiscal_period_id, ixbrl, "2026-04-03")
    return ixbrl

  async def test_fills_in_the_agm_recorded_after_the_lock_dates_the_intyg_today_and_clears_the_agm_warnings(self, report: Report) -> None:
    decision = "Hela resultatet balanseras i ny räkning."
    report.session.add(
      ArsredovisningNarrative(**report.owner, agm_date=date(2026, 4, 2), agm_disposition_outcome="alternative_decision", agm_disposition_decision=decision)
    )
    await report.session.flush()
    ixbrl = frozen_input(
      AGM_DATE_MISSING_WARNING,
      AGM_DECISION_MISSING_WARNING,
      "Datum för årsstämma saknas. Fastställelseintyget i PDF:en lämnas tomt på datumraden tills det fylls i nedan.",
      FROZEN_WARNING,
    )
    ixbrl["faststallelseintyg"] |= {"arsstamma_datum": None, "resultatdisposition_outcome": None}

    intyg = (await self._overlay(report.session, report.seeded, ixbrl))["faststallelseintyg"]

    assert (intyg["arsstamma_datum"], intyg["genererat_datum"]) == ("2026-04-02", "2026-04-03")
    assert (intyg["resultatdisposition_outcome"], intyg["resultatdisposition_decision"]) == ("alternative_decision", decision)
    assert ixbrl["warnings"] == [FROZEN_WARNING]

  async def test_keeps_what_the_version_froze_and_its_warnings_when_nothing_was_recorded_since(self, report: Report) -> None:
    ixbrl = frozen_input(AGM_DATE_MISSING_WARNING)
    ixbrl["faststallelseintyg"]["arsstamma_datum"] = None
    intyg = (await self._overlay(report.session, report.seeded, ixbrl))["faststallelseintyg"]
    assert (intyg["arsstamma_datum"], intyg["resultatdisposition_outcome"], intyg["genererat_datum"]) == (None, "proposal_approved", "2026-04-03")
    assert ixbrl["warnings"] == [AGM_DATE_MISSING_WARNING]

  async def test_refuses_to_build_the_file_when_the_agm_cannot_be_read(self, report: Report, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_args: Any) -> None:
      raise ConnectionResetError("connection reset")

    monkeypatch.setattr(version_ixbrl, "get_agm_decision", failing)
    with pytest.raises(ConnectionResetError):
      await self._overlay(report.session, report.seeded, frozen_input())
