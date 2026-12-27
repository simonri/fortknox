"""The board's BankID signing (src/lib/bokslut/arsredovisning/__tests__/bankid-signing.test.ts), against Postgres: a locked
version, one signer per pending slot, one track per version, one open request at a time; the e-signing copy is rendered and
archived only on the real call. Corporate's signing requests, not ported yet, are faked."""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.annual_report import file_service
from api.annual_report.bankid_signing import slot_covered_by_bankid_signing
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.closing import service as closing
from api.signing import requests as signing
from api.tests.annual_report.versions import LOCKED, ReportVersions
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PDF = b"%PDF-1.7\nsigning copy\n%%EOF"


def signer(slot_id: UUID, email: str | None = "anna@example.se", **fields: Any) -> dict[str, Any]:
  return {"signature_id": str(slot_id), "email": email, "user_id": None, "personal_number": None, **fields}


@dataclass
class Board(ReportVersions):
  """A version waiting for the signatures of Anna and Bo."""

  ctx: OperationContext = field(init=False)
  version: UUID = field(init=False)
  refusal: str | None = None
  added: int = 0
  checked: list[Any] = field(default_factory=list)
  created: list[Any] = field(default_factory=list)
  rendered: list[tuple[str, str]] = field(default_factory=list)
  rollouts: list[tuple[UUID, bool]] = field(default_factory=list)

  async def request(self, *signers: dict[str, Any], dry_run: bool = False, version: UUID | None = None, **fields: Any) -> OperationOutcome:
    return await closing.request_arsredovisning_signatures(
      self.ctx,
      {
        "fiscal_period_id": str(self.seeded.fiscal_period_id),
        "version_id": str(version or self.version),
        "signers": list(signers),  # type: ignore[typeddict-item]
        "message": None,
        "expires_in_days": None,
        "send_email": None,
        "created_via": "app",
        **fields,  # type: ignore[typeddict-item]
      },
      dry_run=dry_run,
    )

  async def slot(self, *args: Any, **fields: Any) -> UUID:
    """Each slot a second after the one before."""
    self.added += 1
    return await super().slot(*args, created_at=LOCKED + timedelta(seconds=self.added), **fields)

  async def anna(self, **fields: Any) -> UUID:
    return await self.slot(self.version, "Styrelseledamot", "Anna Svensson", **fields)

  async def bo(self, **fields: Any) -> UUID:
    return await self.slot(self.version, "VD", "Bo Berg", **fields)

  async def revisor(self, **fields: Any) -> UUID:
    return await self.slot(self.version, "Auktoriserad revisor", "Rita Revisor", **fields)

  async def request_status(self, request_id: UUID) -> tuple[Any, ...]:
    row = await self.session.execute(text("SELECT status, cancelled_at IS NOT NULL FROM signing_requests WHERE id = :id"), {"id": request_id})
    return tuple(row.one())

  async def sign_with_bankid(self, request_id: UUID) -> None:
    """What record_signing_signature (corporate) writes for the request's one signer, whose request is then closed."""
    signer_id = await self.session.scalar(text("SELECT id FROM signing_request_signers WHERE signing_request_id = :id"), {"id": request_id})
    await self.session.execute(text("SELECT set_config('gnubok.recording_signature', :id, true)"), {"id": str(signer_id)})
    await self.session.execute(
      text("""
        UPDATE signing_request_signers
        SET status = 'signed', signed_at = now(), bankid_given_name = 'Bo', bankid_surname = 'Berg', user_visible_data = 'text' WHERE id = :id
      """),
      {"id": signer_id},
    )
    await self.session.execute(text("SELECT set_config('gnubok.recording_signature', '', true)"))
    await self.session.execute(text("UPDATE signing_requests SET status = 'cancelled', cancelled_at = now() WHERE id = :id"), {"id": request_id})

  async def documents(self) -> list[Any]:
    return list(
      await self.session.execute(
        text("SELECT id, user_id, file_name, mime_type, upload_source FROM document_attachments WHERE company_id = :c AND file_name <> 'A31_underlag.pdf'"),
        {"c": self.seeded.company_id},
      )
    )


@pytest_asyncio.fixture
async def board(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Board:
  board = Board(session, await seed_company(session))
  board.ctx = OperationContext(session=session, company_id=board.seeded.company_id, user_id=board.seeded.user_id, log=structlog.get_logger())
  board.version = await board.add()

  async def signing_start_refusal(_session: Any, company_id: UUID, *, arsredovisning: bool = False) -> str | None:
    board.rollouts.append((company_id, arsredovisning))
    return board.refusal

  async def check_signers(_session: Any, _company_id: UUID, signers: Any, *, same_person_may_sign_twice: bool = False) -> OperationOutcome:
    board.checked.append((signers, same_person_may_sign_twice))
    return OperationOutcome(ok=True, data=signers)

  async def create_signing_request(_ctx: OperationContext, input_: Any) -> OperationOutcome:
    board.created.append(input_)
    return OperationOutcome(ok=True, data={"signing_request_id": "request-1"})

  async def e_signing_pdf(_ctx: OperationContext, fiscal_period_id: str, version_id: str) -> OperationOutcome:
    board.rendered.append((fiscal_period_id, version_id))
    return OperationOutcome(ok=True, data={"filename": "ar.pdf", "bytes": PDF, "contentType": "application/pdf", "versionId": version_id})

  monkeypatch.setattr(signing, "signing_start_refusal", signing_start_refusal)
  monkeypatch.setattr(signing, "check_signers", check_signers)
  monkeypatch.setattr(signing, "create_signing_request", create_signing_request)
  monkeypatch.setattr(file_service, "get_arsredovisning_e_signing_pdf", e_signing_pdf)
  return board


class TestRequestArsredovisningSignatures:
  async def test_refuses_when_signing_is_not_open_for_the_company_or_not_in_its_plan_asking_for_the_arsredovisning_rollout(self, board: Board) -> None:
    slot = await board.anna()
    for board.refusal, dry_run in (("SIGNING_UNAVAILABLE", False), ("SIGNING_CAPABILITY_BLOCKED", True)):
      outcome = await board.request(signer(slot), dry_run=dry_run)
      assert (outcome.ok, outcome.code) == (False, board.refusal)
    assert board.rollouts == [(board.seeded.company_id, True)] * 2
    assert board.created == []

  async def test_refuses_a_version_that_is_not_waiting_for_signatures(self, board: Board) -> None:
    superseded = await board.add(number=2, status="superseded")
    slot = await board.slot(superseded)
    assert (await board.request(signer(slot), version=superseded)).code == "ARSREDOVISNING_VERSION_NOT_SIGNABLE"

  async def test_refuses_a_version_whose_board_has_nothing_left_to_sign(self, board: Board) -> None:
    assert (await board.request()).code == "ARSREDOVISNING_VERSION_NOT_SIGNABLE"
    await board.revisor()
    assert (await board.request()).code == "ARSREDOVISNING_VERSION_NOT_SIGNABLE"
    await board.anna(signed="bankid")
    assert (await board.request()).code == "ARSREDOVISNING_VERSION_NOT_SIGNABLE"

  async def test_answers_not_found_for_a_version_of_another_company(self, board: Board) -> None:
    other = ReportVersions(board.session, await seed_company(board.session))
    assert (await board.request(version=await other.add())).code == "NOT_FOUND"
    assert (await board.request(version=uuid4())).code == "NOT_FOUND"

  async def test_keeps_a_version_with_a_signature_recorded_by_hand_on_that_track(self, board: Board) -> None:
    await board.anna(signed="paper_original")
    outcome = await board.request(signer(await board.bo()))
    assert (outcome.ok, outcome.code) == (False, "ARSREDOVISNING_SIGNING_TRACK_MIXED")

  async def test_refuses_a_version_with_a_declined_slot(self, board: Board) -> None:
    await board.anna(status="declined")
    outcome = await board.request(signer(await board.bo()))
    assert (outcome.code, outcome.details) == ("SIGNATURE_INVALID_TRANSITION", {"reason": "declined_slot"})

  async def test_refuses_a_second_open_request_on_the_same_version(self, board: Board) -> None:
    anna, bo = await board.anna(), await board.bo()
    open_request = await board.bankid_request(board.version, anna, bo)
    outcome = await board.request(signer(anna))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SIGNING_REQUEST_ALREADY_OPEN", {"signing_request_id": str(open_request)})
    assert await board.request_status(open_request) == ("open", False)

  async def test_cancels_an_open_request_past_its_expiry_and_sends_the_version_again(self, board: Board) -> None:
    anna, bo = await board.anna(), await board.bo()
    expired = await board.bankid_request(board.version, anna, bo, expires_in_days=-1)
    assert (await board.request(signer(anna), dry_run=True)).ok
    assert await board.request_status(expired) == ("open", False)
    assert (await board.request(signer(anna))).ok
    assert await board.request_status(expired) == ("cancelled", True)
    assert len(board.created) == 1

  async def test_refuses_a_signer_for_a_slot_that_is_not_pending_on_the_version(self, board: Board) -> None:
    anna = await board.anna()
    outcome = await board.request(signer(uuid4()))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SIGNING_SIGNERS_INVALID", {"reason": "unknown_slot"})
    twice = await board.request(signer(anna), signer(anna, "anna@annan.se"))
    assert (twice.code, twice.details) == ("SIGNING_SIGNERS_INVALID", {"reason": "duplicate_slot"})

  async def test_previews_every_pending_slot_rendering_and_archiving_nothing(self, board: Board) -> None:
    anna, bo = await board.anna(), await board.bo()
    outcome = await board.request(signer(anna), dry_run=True)
    period = (
      await board.session.execute(text("SELECT id, period_start, period_end FROM fiscal_periods WHERE id = :id"), {"id": board.seeded.fiscal_period_id})
    ).one()
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "fiscal_period_id": str(period.id),
      "annual_report_version_id": str(board.version),
      "title": f"Årsredovisning för räkenskapsåret {period.period_start} till {period.period_end}",
      "signers": [
        {"signature_id": str(anna), "name": "Anna Svensson", "role": "Styrelseledamot", "email": "anna@example.se", "email_will_be_sent": True},
        {"signature_id": str(bo), "name": "Bo Berg", "role": "VD", "email": None, "email_will_be_sent": False},
      ],
      "urls": None,
    }
    # One person may hold two slots.
    assert [(len(signers), twice) for signers, twice in board.checked] == [(2, True)]
    assert (board.rendered, await board.documents(), board.created) == ([], [], [])
    unsent = await board.request(signer(anna), dry_run=True, send_email=False)
    assert unsent.preview["signers"][0]["email_will_be_sent"] is False

  async def test_the_preview_answers_the_signer_rules_refusal(self, board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    refused = OperationOutcome(ok=False, code="SIGNING_SIGNERS_INVALID", details={"reason": "not_a_member"})

    async def check_signers(*_args: Any, **_options: Any) -> OperationOutcome:
      return refused

    monkeypatch.setattr(signing, "check_signers", check_signers)
    assert await board.request(signer(await board.anna()), dry_run=True) is refused

  async def test_archives_the_e_signing_copy_and_covers_each_pending_slot_with_its_own_signer(self, board: Board) -> None:
    anna, bo = await board.anna(), await board.bo()
    outcome = await board.request(signer(anna, personal_number="199001011234"), message="Hej", expires_in_days=14, send_email=False)
    assert outcome.data == {"signing_request_id": "request-1"}
    assert board.rendered == [(str(board.seeded.fiscal_period_id), str(board.version))]
    (document,) = await board.documents()
    assert tuple(document)[1:] == (board.seeded.user_id, "ar.pdf", "application/pdf", "system")
    (created,) = board.created
    title = created.pop("title")
    assert title.startswith("Årsredovisning för räkenskapsåret ")
    assert created == {
      "document_id": str(document.id),
      "message": "Hej",
      "expires_in_days": 14,
      "send_email": False,
      "created_via": "app",
      "annual_report_version_id": str(board.version),
      "signers": [
        {
          "name": "Anna Svensson",
          "role_label": "Styrelseledamot",
          "email": "anna@example.se",
          "user_id": None,
          "personal_number": "199001011234",
          "annual_report_signature_id": str(anna),
        },
        {"name": "Bo Berg", "role_label": "VD", "email": None, "user_id": None, "personal_number": None, "annual_report_signature_id": str(bo)},
      ],
    }

  async def test_a_copy_that_cannot_be_rendered_sends_nothing(self, board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = OperationOutcome(ok=False, code="SIGNING_SUBJECT_CHANGED")

    async def e_signing_pdf(*_args: Any) -> OperationOutcome:
      return failed

    monkeypatch.setattr(file_service, "get_arsredovisning_e_signing_pdf", e_signing_pdf)
    assert await board.request(signer(await board.anna())) is failed
    assert (await board.documents(), board.created) == ([], [])


class TestTheRevisorsPateckningAndTheBoardsRequest:
  async def test_leaves_the_revisor_out_of_the_request(self, board: Board) -> None:
    anna, _, bo = await board.anna(), await board.revisor(), await board.bo()
    await board.request(signer(anna))
    assert [sent["annual_report_signature_id"] for sent in board.created[0]["signers"]] == [str(anna), str(bo)]

  async def test_does_not_count_a_pateckning_recorded_by_hand_as_the_board_signing_on_paper(self, board: Board) -> None:
    anna = await board.anna()
    await board.revisor(signed="paper_original")
    assert (await board.request(signer(anna))).ok

  async def test_refuses_a_request_for_the_revisor_slot(self, board: Board) -> None:
    await board.anna()
    assert (await board.request(signer(await board.revisor()))).code == "SIGNING_SIGNERS_INVALID"


class TestSlotCoveredByBankidSigning:
  async def test_is_covered_by_a_signature_or_by_an_open_request_and_free_otherwise(self, board: Board) -> None:
    anna, bo = await board.anna(), await board.bo()

    async def covered(slot: UUID) -> bool:
      return await slot_covered_by_bankid_signing(board.session, board.seeded.company_id, slot)

    assert await covered(anna) is False
    request = await board.bankid_request(board.version, anna)
    assert (await covered(anna), await covered(bo)) == (True, False)
    await board.session.execute(text("UPDATE signing_requests SET status = 'cancelled', cancelled_at = now() WHERE id = :id"), {"id": request})
    assert await covered(anna) is False
    await board.sign_with_bankid(await board.bankid_request(board.version, bo))
    assert await covered(bo) is True
