"""Port of src/extensions/general/bolagsverket/__tests__/submission-service.test.ts.

The TS queued Supabase answers and mocked the document generator, the preflight and the archive. Here the versions, the signatures, the
submissions and their triggers are real, and so are the generator, the preflight and the document service (over an in-memory bucket).
Bolagsverket and Arelle are the doubles."""

import base64
import dataclasses
import hashlib
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.annual_report.ixbrl.input_warnings import NOT_ALL_SIGNED_WARNING
from api.annual_report.version_service import _json_value
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.company_lookup.bolagsverket import submission_service
from api.company_lookup.bolagsverket.client import BolagsverketClient, BolagsverketClientConfig
from api.company_lookup.bolagsverket.schemas import PollSchema, RevisionsberattelseSchema, SubmitSchema
from api.company_lookup.bolagsverket.submission_service import (
  BolagsverketSubmissionError,
  ServiceDeps,
  SubmitParams,
  SubmitRevisionsberattelseParams,
  Undertecknare,
  apply_handelse,
  arsredovisning_handling_typ,
  ensure_subscription,
  get_orgnr,
  handle_webhook,
  hash_pnr,
  inspect_revisionsberattelse,
  submit_arsredovisning,
  submit_revisionsberattelse,
)
from api.models.closing import AnnualReportProfile, AnnualReportValidationRun, AnnualReportVersion, ArsredovisningSignatureRequest, ArsredovisningSubmission
from api.models.company_lookup import BolagsverketAvtalAcceptance, BolagsverketSubscription
from api.tests.annual_report.ixbrl_inputs import make_input, make_k3_input
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.bookkeeping.documents_fakes import FakeBucket
from api.tests.bookkeeping.documents_fakes import bucket_fixture as bucket_fixture
from api.tests.bookkeeping.engine_api05 import Emitted, record_events
from api.tests.closing.write_paths import files_that
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

APP = "https://api.test"
HOOK = f"{APP}/extensions/ext/bolagsverket/webhook"
ORGNR = "5560001111"
PNR = "198001019879"
TOKEN = {"token": "tok-1", "avtalstext": "Avtalstext", "avtalstextAndrad": "2017-12-06"}
KARL = {"signer_name": "Karl Karlsson", "role": "Styrelseledamot", "signed_at": datetime(2026, 2, 20, 10, tzinfo=UTC)}
RITA = {
  "signer_name": "Rita Revisor",
  "role": "Auktoriserad revisor",
  "signed_at": datetime(2026, 2, 21, 10, tzinfo=UTC),
  "pateckning_opinion": "unmodified",
}
SIGNER = Undertecknare(pnr=PNR, fornamn="Karl", efternamn="Karlsson", epost="anna@example.com", roll="Styrelseledamot")
REVISOR = Undertecknare(pnr="197501019876", fornamn="Rita", efternamn="Revisor", epost="rita@revisor.se")
PASSED = {"status": "passed", "validator_version": "test", "issues": []}
RB_XHTML = (
  '<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>Revisionsberättelse</title></head><body>'
  + '<div style="display:none"><ix:header><ix:references><link:schemaRef xlink:type="simple" '
  + 'xlink:href="http://xbrl.taxonomier.se/se/fr/ar/rar/2020-12-01/se-ar-rar-2020-12-01.xsd"/></ix:references></ix:header></div></body></html>'
)


class FakeClient(BolagsverketClient):
  """Bolagsverket, which accepts everything unless told otherwise."""

  def __init__(self) -> None:
    super().__init__(BolagsverketClientConfig(environment="test"))
    self.create_inlamning_token = AsyncSpy(TOKEN)  # type: ignore[method-assign]
    self.create_checksum_token = AsyncSpy({**TOKEN, "token": "tok-2"})  # type: ignore[method-assign]
    self.create_checksum = AsyncSpy({"kontrollsumma": "ksum", "algoritm": "SHA-256"})  # type: ignore[method-assign]
    self.kontrollera = AsyncSpy({"orgnr": ORGNR, "utfall": []})  # type: ignore[method-assign]
    info = {"typ": "arsredovisning_komplett", "dokumentlangd": 1, "idnummer": "49679", "sha256checksumma": "sha256"}
    self.lamna_in = AsyncSpy(  # type: ignore[method-assign]
      {"orgnr": ORGNR, "avsandare": "avs", "undertecknare": "und", "handlingsinfo": info, "url": "https://ext.bolagsverket.se/eu/49679"}
    )
    self.create_subscription = AsyncSpy()  # type: ignore[method-assign]


class World:
  """A company with the räkenskapsår 2025, and what it has filed."""

  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, period_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user_id, self.company_id, self.period_id = session, user_id, company_id, period_id
    self.client, self.log = FakeClient(), RecordingLog()
    self.emitted: Emitted = record_events(monkeypatch)
    self.arelle = AsyncSpy(PASSED)
    monkeypatch.setattr(submission_service, "validate_ixbrl_with_arelle", self.arelle)

  @property
  def owner(self) -> dict[str, UUID]:
    return {"company_id": self.company_id, "user_id": self.user_id, "fiscal_period_id": self.period_id}

  @property
  def deps(self) -> ServiceDeps:
    return ServiceDeps(session=self.session, client=self.client, app_url=APP, log=self.log)

  async def add(self, row: Any) -> Any:
    self.session.add(row)
    await self.session.flush()
    return row

  async def accept(self) -> None:
    await self.add(BolagsverketAvtalAcceptance(company_id=self.company_id, user_id=self.user_id, avtalstext_andrad="2017-12-06"))

  async def version(self, *signatures: dict[str, Any], ixbrl: Any = None, eligible: bool = True) -> UUID:
    """A signed version: its slots are signed one by one, and the last one signs it (complete_annual_report_version_signing)."""
    ixbrl = ixbrl or make_input()
    issues = [] if eligible else [{"code": "AR-DIGITAL-AUDIT"}]
    version = await self.add(
      AnnualReportVersion(
        **self.owner,
        version_number=1,
        schema_version="1.0",
        framework="k2",
        status="ready_for_signature",
        report_data={},
        ixbrl_data=_json_value(ixbrl),
        content_hash="a" * 64,
        entry_point=ixbrl["entry_point_id"],
        taxonomy_version="2024-09-12",
        validation_summary={"digital_filing_eligible": eligible, "digital_issues": issues},
        finalized_at=datetime(2026, 2, 19, tzinfo=UTC),
      )
    )
    version_id: UUID = version.id
    slots = []
    for signature in signatures or (KARL,):
      slot = ArsredovisningSignatureRequest(**self.owner, annual_report_version_id=version_id, role=signature["role"], signer_name=signature["signer_name"])
      slots.append((await self.add(slot), signature))
    for slot, signature in slots:
      evidence = {"signing_method": "paper_original", "evidence_reference": "archive:A-1", "evidence_recorded_at": signature["signed_at"]}
      signed = {key: value for key, value in signature.items() if key not in ("role", "signer_name")}
      model = ArsredovisningSignatureRequest
      await self.session.execute(update(model).where(model.id == slot.id).values(status="signed", **evidence, **signed))
    self.session.expire_all()
    return version_id

  async def submission(self, status: str, **fields: Any) -> UUID:
    values = {"taxonomy_version": "2024-09-12", "entry_point": "k2-ab-risbs-2024-09-12", **fields}
    submission_id: UUID = (await self.add(ArsredovisningSubmission(**self.owner, status=status, **values))).id
    return submission_id

  async def subscribe(self, secret: str = "s3cret") -> UUID:
    row = BolagsverketSubscription(
      company_id=self.company_id,
      user_id=self.user_id,
      orgnr=ORGNR,
      url=HOOK,
      auth_secret=secret,
      environment="test",
      expires_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    subscription_id: UUID = (await self.add(row)).id
    return subscription_id

  async def rows[T](self, model: type[T]) -> list[T]:
    self.session.expire_all()
    return list(await self.session.scalars(select(model).where(model.company_id == self.company_id)))  # type: ignore[attr-defined]

  async def only[T](self, model: type[T]) -> T:
    (row,) = await self.rows(model)
    return row

  def params(self, version_id: UUID, **changes: Any) -> SubmitParams:
    params = SubmitParams(
      company_id=str(self.company_id),
      user_id=str(self.user_id),
      fiscal_period_id=str(self.period_id),
      annual_report_version_id=str(version_id),
      avsandare_pnr=PNR,
      undertecknare=SIGNER,
    )
    return dataclasses.replace(params, **changes)

  def rb_params(self, xhtml: str = RB_XHTML) -> SubmitRevisionsberattelseParams:
    return SubmitRevisionsberattelseParams(
      company_id=str(self.company_id),
      user_id=str(self.user_id),
      fiscal_period_id=str(self.period_id),
      avsandare_pnr=PNR,
      undertecknare=REVISOR,
      xhtml=xhtml,
      notifiering_epost=["anna@example.com"],
    )

  async def refused(self, version_id: UUID, **changes: Any) -> BolagsverketSubmissionError:
    with pytest.raises(BolagsverketSubmissionError) as raised:
      await submit_arsredovisning(self.deps, self.params(version_id, **changes))
    assert self.client.lamna_in.calls == []
    return raised.value

  async def rb_refused(self) -> BolagsverketSubmissionError:
    with pytest.raises(BolagsverketSubmissionError) as raised:
      await submit_revisionsberattelse(self.deps, self.rb_params())
    return raised.value


@pytest_asyncio.fixture
async def make_world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
  async def make() -> World:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id)
    period_id = await insert_fiscal_period(session, user_id, company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    await upsert_settings(session, company_id, user_id, org_number="556000-1111")
    return World(session, user_id, company_id, period_id, monkeypatch)

  return make


@pytest_asyncio.fixture
async def world(make_world: Callable[..., Any], bucket: FakeBucket) -> World:
  made: World = await make_world()
  return made


def message(status: str = "arsred_inkommen", *handlings: tuple[str, str], **changes: Any) -> Any:
  info = [{"handling": handling, "idnummer": idnummer} for handling, idnummer in handlings or [("arsredovisning", "49679")]]
  data = {"version": "2.0", "handlingsinfo": info, "status": status}
  return {"typ": "AR-v2", "id": ORGNR, "nr": 3, "tid": "2026-06-01T10:00:00.000+02:00", "data": data, **changes}


class TestEnsureSubscription:
  async def subscribe(self, world: World) -> None:
    await ensure_subscription(world.deps, str(world.company_id), str(world.user_id), ORGNR)

  async def test_registers_a_new_subscription_with_a_secret_of_its_own(self, world: World) -> None:
    await self.subscribe(world)
    stored = await world.only(BolagsverketSubscription)
    assert (stored.user_id, stored.orgnr, stored.url, stored.environment) == (world.user_id, ORGNR, HOOK, "test")
    assert len(stored.auth_secret) == 32
    assert world.client.create_subscription.last == (HOOK, ORGNR, stored.auth_secret)
    assert timedelta(days=180) < stored.expires_at - stored.subscribed_at < timedelta(days=185)

  async def test_renews_the_companys_subscription_with_its_stored_secret(self, world: World, make_world: Callable[..., Any]) -> None:
    # A company that shares the orgnr but not the secret.
    other: World = await make_world()
    await other.subscribe("another-secret")
    subscription_id = await world.subscribe("stored-secret")
    await self.subscribe(world)
    assert world.client.create_subscription.last == (HOOK, ORGNR, "stored-secret")
    stored = await world.only(BolagsverketSubscription)
    assert (stored.id, stored.auth_secret) == (subscription_id, "stored-secret")
    assert stored.expires_at > datetime.now(UTC) + timedelta(days=180)

  async def test_a_company_with_the_same_orgnr_shares_the_secret(self, world: World, make_world: Callable[..., Any]) -> None:
    await world.subscribe("shared")
    other: World = await make_world()
    async with company_scope(other.session, other.user_id, other.company_id):
      await self.subscribe(other)
    assert other.client.create_subscription.last == (HOOK, ORGNR, "shared")
    assert (await other.only(BolagsverketSubscription)).auth_secret == "shared"

  async def test_no_route_takes_a_secret(self) -> None:
    for body in (SubmitSchema, RevisionsberattelseSchema, PollSchema):
      assert not {"secret", "auth_secret"} & set(body.model_fields)

  async def test_refuses_an_address_bolagsverket_cannot_reach(self, world: World) -> None:
    deps = dataclasses.replace(world.deps, app_url="")
    with pytest.raises(RuntimeError, match="FORTKNOX_API_BASE_URL saknas"):
      await ensure_subscription(deps, str(world.company_id), str(world.user_id), ORGNR)
    assert world.client.create_subscription.calls == []

  @pytest.mark.parametrize(
    ("start", "end"),
    [
      (date(2026, 1, 15), date(2026, 7, 15)),
      (date(2026, 8, 31), date(2027, 3, 3)),
      (date(2026, 12, 31), date(2027, 7, 1)),
      (date(2026, 6, 30), date(2026, 12, 30)),
    ],
  )
  async def test_six_months_are_counted_as_javascript_counts_them(self, start: date, end: date) -> None:
    at = datetime(start.year, start.month, start.day, 12, tzinfo=UTC)
    assert submission_service._in_six_months(at).date() == end


class TestOrgnrAndPnr:
  async def test_gives_the_10_digit_form_whichever_is_stored_and_refuses_none(self, world: World) -> None:
    for stored in ("556677-8899", "165566778899"):
      await upsert_settings(world.session, world.company_id, world.user_id, org_number=stored)
      assert await get_orgnr(world.session, str(world.company_id)) == "5566778899"
    await upsert_settings(world.session, world.company_id, world.user_id, org_number="835566778899")
    with pytest.raises(ValueError, match="saknas"):
      await get_orgnr(world.session, str(world.company_id))

  async def test_hashes_a_personnummer_with_the_company(self) -> None:
    hashed = hash_pnr("company-1", "19830101-9876", "test-secret")
    # node:crypto's digest of the same input.
    assert hashed == "9d97ecb51ca12202f96a1a262e1d3a33a25e15f926d90f103d7f8fc5219ee59a"
    assert hash_pnr("company-2", "198301019876", "test-secret") != hashed
    assert hash_pnr("company-1", "198301019876", "test-secret") == hashed


class TestHandleWebhook:
  async def test_rejects_a_message_without_the_matching_auth_header(self, world: World) -> None:
    await world.subscribe("right-secret")
    for header in ("wrong-secret", None):
      assert (await handle_webhook(world.session, message(), header)).status == 401

  async def test_rejects_a_message_for_an_unknown_orgnr(self, world: World) -> None:
    await world.subscribe()
    assert (await handle_webhook(world.session, message(id="5560002222"), "s3cret")).status == 401

  async def test_acknowledges_the_subscription_test_without_touching_submissions(self, world: World) -> None:
    await world.subscribe()
    await world.submission("uploaded", idnummer="49679")
    for test in (message(nr=-1, data={"version": "2.0", "status": "test"}), message(nr=-1)):
      result = await handle_webhook(world.session, test, "s3cret")
      assert (result.status, result.body) == (200, {"ok": True})
    assert (await world.only(ArsredovisningSubmission)).status == "uploaded"

  async def test_applies_a_status_to_the_submission_and_emits(self, world: World) -> None:
    await world.subscribe()
    submission_id = await world.submission("uploaded", idnummer="49679")
    assert (await handle_webhook(world.session, message("arsred_registrerad"), "s3cret")).status == 200
    stored = await world.only(ArsredovisningSubmission)
    assert stored.status == "registrerad"
    assert stored.registered_at is not None
    (changed,) = world.emitted.of("arsredovisning.status_changed")
    assert (changed.submission_id, changed.previous_status, changed.status) == (str(submission_id), "uploaded", "registrerad")
    assert (changed.fiscal_period_id, changed.bolagsverket_status) == (str(world.period_id), "arsred_registrerad")
    assert (changed.user_id, changed.company_id) == (str(world.user_id), str(world.company_id))
    assert len(world.emitted.of("arsredovisning.registered")) == 1

  @pytest.mark.parametrize("data", [{}, []], ids=str)
  async def test_empty_data_is_truthy_and_goes_on_to_the_orgnr_and_auth_checks(self, world: World, data: Any) -> None:
    await world.subscribe()
    result = await handle_webhook(world.session, message(data=data), "s3cret")
    assert (result.status, result.body) == (200, {"ok": True})
    assert (await handle_webhook(world.session, message(data=data), "wrong-secret")).status == 401
    result = await handle_webhook(world.session, message(id="12345", data=data), "s3cret")
    assert (result.status, result.body) == (400, {"ok": False, "reason": "malformed orgnr"})

  @pytest.mark.parametrize("data", [None, False, 0, ""], ids=repr)
  async def test_falsy_data_is_malformed(self, world: World, data: Any) -> None:
    await world.subscribe()
    result = await handle_webhook(world.session, message(data=data), "s3cret")
    assert (result.status, result.body) == (400, {"ok": False, "reason": "malformed"})

  @pytest.mark.parametrize("body", [{}, None, [], "text", {"id": ORGNR}, message(id="12345"), message(id=f"{ORGNR}\n"), message(id=None)])
  async def test_rejects_malformed_payloads(self, session: AsyncSession, body: Any) -> None:
    assert (await handle_webhook(session, body, "s3cret")).status == 400


class TestApplyHandelse:
  async def test_emits_forelagd_and_skips_unknown_statuses(self, world: World) -> None:
    await world.submission("inkommen", idnummer="49679")
    await apply_handelse(world.session, message("arsred_forelaggande_skickat"), [str(world.company_id)])
    assert len(world.emitted.of("arsredovisning.forelagd")) == 1
    before = len(world.emitted.events)
    for status in ("test", "arsred_saknas"):
      await apply_handelse(world.session, message(status), [str(world.company_id)])
    assert len(world.emitted.events) == before
    assert (await world.only(ArsredovisningSubmission)).status == "forelagd"

  async def test_does_not_emit_when_the_status_is_already_the_stored_one(self, world: World) -> None:
    await world.submission("inkommen", idnummer="49679")
    await apply_handelse(world.session, message(), [str(world.company_id)])
    assert world.emitted.events == []

  async def test_logs_a_refused_transition(self, world: World) -> None:
    await world.submission("registrerad", idnummer="49679")
    await apply_handelse(world.session, message(), [str(world.company_id)], world.log)
    ((logged, fields),) = world.log.calls["warn"]
    assert "rejected" in logged
    assert (fields["fromStatus"], fields["toStatus"]) == ("registrerad", "inkommen")
    assert "Ogiltig statusövergång" in fields["dbError"]
    assert world.emitted.events == []

  async def test_without_an_idnummer_the_newest_open_arsredovisning_moves(self, world: World) -> None:
    older, newer, newest = (datetime(2026, 5, day, tzinfo=UTC) for day in (1, 2, 3))
    untouched = await world.submission("uploaded", created_at=older)
    moved = await world.submission("unknown", created_at=newer)
    await world.submission("uploaded", created_at=newest, handling_typ="revisionsberattelse")
    without = message(data={"version": "2.0", "status": "arsred_inkommen"})
    await apply_handelse(world.session, without, [str(world.company_id)])
    statuses = {row.id: row.status for row in await world.rows(ArsredovisningSubmission)}
    assert (statuses[moved], statuses[untouched]) == ("inkommen", "uploaded")
    assert sorted(statuses.values()) == ["inkommen", "uploaded", "uploaded"]

  async def test_a_submission_whose_user_is_deleted_still_moves(self, world: World) -> None:
    submission_id = await world.submission("uploaded", idnummer="49679")
    await world.session.execute(text("UPDATE arsredovisning_submissions SET user_id = NULL WHERE id = :id"), {"id": submission_id})
    await apply_handelse(world.session, message("arsred_registrerad"), [str(world.company_id)])
    assert [payload.user_id for _, payload in world.emitted.events] == [None, None]


class TestSubmitArsredovisning:
  async def test_refuses_while_a_submission_of_the_period_is_open(self, world: World) -> None:
    version_id = await world.version()
    open_id = await world.submission("uploaded")
    error = await world.refused(version_id)
    assert (error.code, error.details) == ("BOLAGSVERKET_SUBMISSION_EXISTS", {"submission_id": str(open_id), "status": "uploaded"})
    assert world.client.create_inlamning_token.calls == []

  async def test_refuses_a_version_that_is_missing_or_not_signed(self, world: World) -> None:
    assert (await world.refused(uuid4())).code == "BOLAGSVERKET_VERSION_NOT_FOUND"
    version_id = await world.version()
    await world.session.execute(text("UPDATE annual_report_versions SET status = 'superseded' WHERE id = :id"), {"id": version_id})
    world.session.expire_all()
    assert (await world.refused(version_id)).code == "BOLAGSVERKET_VERSION_NOT_SIGNED"

  async def test_blocks_a_version_that_may_not_be_filed_digitally(self, world: World) -> None:
    error = await world.refused(await world.version(eligible=False))
    assert (error.code, error.details) == ("BOLAGSVERKET_DIGITAL_INELIGIBLE", {"issues": [{"code": "AR-DIGITAL-AUDIT"}]})

  async def test_does_not_file_a_k3_version_once_the_flag_is_off(self, world: World) -> None:
    version_id = await world.version(ixbrl=make_k3_input())
    error = await world.refused(version_id)
    assert (error.code, error.details) == ("BOLAGSVERKET_K3_FILING_CLOSED", {"annual_report_version_id": str(version_id)})

  @pytest.mark.parametrize("change", [{"fornamn": "Någon annan"}, {"efternamn": "Karlson"}, {"roll": "VD"}])
  async def test_requires_the_certificate_signer_of_the_version(self, world: World, change: dict[str, str]) -> None:
    await world.accept()
    error = await world.refused(await world.version(), undertecknare=dataclasses.replace(SIGNER, **change))
    assert error.code == "BOLAGSVERKET_CERTIFICATE_SIGNER_MISMATCH"

  async def test_the_signers_name_and_role_compare_in_the_taxonomys_words(self, world: World) -> None:
    await world.accept()
    signer = dataclasses.replace(SIGNER, fornamn=" KARL ", roll="Styrelseordförande")
    result = await submit_arsredovisning(world.deps, world.params(await world.version(), undertecknare=signer))
    assert result["outcome"] == "uploaded"

  @pytest.mark.parametrize("missing", [{"status": "pending"}, {"signed_at": None}, {"signing_method": None}, {"evidence_reference": None}, None], ids=str)
  async def test_needs_evidence_of_every_signature(self, world: World, monkeypatch: pytest.MonkeyPatch, missing: dict[str, Any] | None) -> None:
    await world.accept()
    version_id = await world.version()
    evidence = {"status": "signed", "signing_method": "paper_original", "evidence_reference": "archive:A-1", "pateckning_opinion": None}
    # The database refuses such a slot on a signed version, so the read answers it. The last case is a version without slots.
    slots = [] if missing is None else [ArsredovisningSignatureRequest(**KARL, **evidence), ArsredovisningSignatureRequest(**{**KARL, **evidence, **missing})]
    monkeypatch.setattr(submission_service.annual_report_repository, "version_signatures", AsyncSpy(slots))
    assert (await world.refused(version_id)).code == "BOLAGSVERKET_SIGNATURE_EVIDENCE_INCOMPLETE"

  async def test_asks_for_the_avtalstext_until_this_version_of_it_is_accepted(self, world: World) -> None:
    version_id = await world.version()
    for accepted in (None, "2016-01-01"):
      result = await submit_arsredovisning(world.deps, world.params(version_id, accepted_avtalstext_andrad=accepted))
      assert result == {"outcome": "avtal_required", "avtalstext": "Avtalstext", "avtalstextAndrad": "2017-12-06"}
    assert await world.rows(BolagsverketAvtalAcceptance) == []
    result = await submit_arsredovisning(world.deps, world.params(version_id, accepted_avtalstext_andrad="2017-12-06"))
    assert result["outcome"] == "uploaded"
    acceptance = await world.only(BolagsverketAvtalAcceptance)
    assert (acceptance.user_id, acceptance.avtalstext_andrad) == (world.user_id, "2017-12-06")

  async def test_a_failed_preflight_stores_and_sends_nothing(self, world: World) -> None:
    await world.accept()
    ixbrl = make_input()
    ixbrl["faststallelseintyg"]["arsstamma_datum"] = None
    result = await submit_arsredovisning(world.deps, world.params(await world.version(ixbrl=ixbrl)))
    assert result["outcome"] == "preflight_failed"
    assert any(issue["severity"] == "error" for issue in result["issues"])
    assert await world.rows(ArsredovisningSubmission) == []
    assert world.client.create_checksum_token.calls == []

  async def test_files_the_exact_bytes_it_validated_and_archived(self, world: World, bucket: FakeBucket) -> None:
    await world.accept()
    # The lock froze a warning the signatures have answered since.
    version_id = await world.version(ixbrl=make_input() | {"warnings": [NOT_ALL_SIGNED_WARNING]})
    result = await submit_arsredovisning(world.deps, world.params(version_id, kvittens_epost=["kvitto@example.com"]))
    stored = await world.only(ArsredovisningSubmission)
    assert result == {
      "outcome": "uploaded",
      "submissionId": str(stored.id),
      "handlingTyp": "arsredovisning_komplett",
      "idnummer": "49679",
      "sha256": "sha256",
      "url": "https://ext.bolagsverket.se/eu/49679",
      "utfall": [],
    }

    (validated,) = world.arelle.last
    assert 'content="ksum"' in validated
    (blob,) = bucket.objects.values()
    assert blob.data == validated.encode()
    (token, _file, typ), _ = world.client.kontrollera.calls[0]
    assert (token, typ) == ("tok-1", "arsredovisning_komplett")
    sent = world.client.lamna_in.calls[0][1]
    assert base64.b64decode(sent.pop("file_base64")) == validated.encode()
    assert sent == {
      "undertecknare": PNR,
      "epostadresser": ["anna@example.com"],
      "kvittensepostadresser": ["kvitto@example.com"],
      "notifiering_epostadresser": None,
      "typ": "arsredovisning_komplett",
    }

    runs = {run.validation_layer: run for run in await world.rows(AnnualReportValidationRun)}
    digest = hashlib.sha256(validated.encode()).hexdigest()
    assert {layer: (run.status, run.artifact_hash, run.version_id) for layer, run in runs.items()} == {
      "local": ("passed", digest, version_id),
      "arelle": ("passed", digest, version_id),
    }
    assert runs["local"].issues == []
    stored = await world.only(ArsredovisningSubmission)
    assert (stored.status, stored.archive_status, stored.idnummer, stored.kontrollsumma) == ("uploaded", "stored", "49679", "ksum")
    assert (stored.undertecknare_namn, stored.undertecknare_pnr_hash, stored.avsandare_pnr_hash) == ("Karl Karlsson", None, None)
    # The TS seed, so an attempt made by Accounted finds its row.
    assert stored.request_key == hashlib.sha256(f"{world.company_id}:{version_id}:test:arsredovisning_komplett".encode()).hexdigest()
    assert stored.uploaded_at is not None
    received = stored.uploaded_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert stored.external_receipt == {
      "idnummer": "49679",
      "sha256_checksumma": "sha256",
      "url": "https://ext.bolagsverket.se/eu/49679",
      "received_at": received,
    }
    name = await world.session.scalar(text("SELECT file_name FROM document_attachments WHERE id = :id"), {"id": stored.dokument_id})
    assert name == "arsredovisning-2025-12-31-inlamnad.xhtml"
    submission_id = str(stored.id)
    assert (await world.only(AnnualReportVersion)).status == "filed"
    (uploaded,) = world.emitted.of("arsredovisning.uploaded")
    assert (uploaded.submission_id, uploaded.idnummer, uploaded.environment) == (submission_id, "49679", "test")
    assert len(await world.rows(BolagsverketSubscription)) == 1

  async def test_no_personnummer_is_stored_or_logged(self, world: World) -> None:
    await world.accept()
    world.client.lamna_in.answer = RuntimeError("inlamning exploded")
    world.client.create_checksum.answer = RuntimeError("no checksum")
    await submit_arsredovisning(world.deps, world.params(await world.version()))
    stored = await world.session.scalar(text("SELECT row_to_json(s)::text FROM arsredovisning_submissions s WHERE company_id = :c"), {"c": world.company_id})
    audited = await world.session.scalar(text("SELECT string_agg(a::text, '') FROM audit_log a WHERE company_id = :c"), {"c": world.company_id})
    assert PNR not in f"{stored}{audited}{world.log.calls}"

  async def test_files_without_a_checksum_when_bolagsverket_gives_none(self, world: World) -> None:
    await world.accept()
    world.client.create_checksum.answer = RuntimeError("no checksum")
    result = await submit_arsredovisning(world.deps, world.params(await world.version()))
    assert result["outcome"] == "uploaded"
    assert "ixbrl.innehall.kontrollsumman" not in world.arelle.last[0]
    assert (await world.only(ArsredovisningSubmission)).kontrollsumma is None
    assert "kontrollsumma generation failed" in world.log.calls["warn"][0][0]

  @pytest.mark.parametrize(("status", "code"), [("failed", "BOLAGSVERKET_ARELLE_FAILED"), ("unavailable", "BOLAGSVERKET_ARELLE_UNAVAILABLE")])
  async def test_arelle_stops_the_filing(self, world: World, status: str, code: str) -> None:
    await world.accept()
    world.arelle.answer = {"status": status, "validator_version": None, "issues": [{"code": "x", "severity": "error", "message": "m"}]}
    error = await world.refused(await world.version())
    assert (error.code, error.details) == (code, {"issues": world.arelle.answer["issues"]})
    assert sorted((run.validation_layer, run.status) for run in await world.rows(AnnualReportValidationRun)) == [("arelle", status), ("local", "passed")]
    assert await world.rows(ArsredovisningSubmission) == []

  async def test_an_uncertain_upload_is_unknown_and_blocks_a_retry(self, world: World) -> None:
    await world.accept()
    version_id = await world.version()
    world.client.lamna_in.answer = RuntimeError("inlamning exploded")
    result = await submit_arsredovisning(world.deps, world.params(version_id))
    assert result["outcome"] == "state_unknown"
    assert (result["idnummer"], result["url"]) == (None, None)
    stored = await world.only(ArsredovisningSubmission)
    assert (stored.status, stored.error_message) == ("unknown", "inlamning exploded")
    with pytest.raises(BolagsverketSubmissionError, match="An active submission \\(unknown\\)"):
      await submit_arsredovisning(world.deps, world.params(version_id))
    assert len(world.client.lamna_in.calls) == 1

  async def test_the_attempt_is_durable_before_the_bytes_leave(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.accept()
    version_id = await world.version()
    seen: list[str] = []
    commit = world.session.commit

    async def committed() -> None:
      await commit()
      seen.append(f"commit:{(await world.only(ArsredovisningSubmission)).status}")

    monkeypatch.setattr(world.session, "commit", committed)
    for name in ("kontrollera", "lamna_in"):
      spy = getattr(world.client, name)

      async def sent(*args: Any, _spy: AsyncSpy = spy, _name: str = name, **kwargs: Any) -> Any:
        seen.append(_name)
        return await _spy(*args, **kwargs)

      monkeypatch.setattr(world.client, name, sent)
    await submit_arsredovisning(world.deps, world.params(version_id))
    assert seen == ["commit:draft", "kontrollera", "commit:sending", "lamna_in", "commit:uploaded"]

  async def test_an_upload_the_database_does_not_take_is_unknown(self, world: World) -> None:
    await world.accept()
    version_id = await world.version()
    # Another filing already holds the idnummer, so neither the receipt nor its recovery can be stored.
    await world.submission("registrerad", idnummer="49679")
    result = await submit_arsredovisning(world.deps, world.params(version_id))
    assert result["outcome"] == "state_unknown"
    assert (result["idnummer"], result["url"]) == ("49679", "https://ext.bolagsverket.se/eu/49679")
    assert "Fortknox kunde inte bekräfta lokal status" in result["message"]
    assert sorted(row.status for row in await world.rows(ArsredovisningSubmission)) == ["registrerad", "sending"]
    assert [logged for logged, _ in world.log.calls["error"]] == [
      "failed to persist uploaded state after successful inlämning: marking unknown",
      "could not persist unknown state after successful remote upload",
    ]
    assert world.emitted.of("arsredovisning.uploaded") == []

  async def test_blocks_the_filing_when_the_bytes_cannot_be_archived(self, world: World, bucket: FakeBucket) -> None:
    await world.accept()
    version_id = await world.version()
    bucket.on_upload = lambda *_: "bucket is full"
    with pytest.raises(RuntimeError, match="Dokumentarkivering misslyckades: .*bucket is full"):
      await submit_arsredovisning(world.deps, world.params(version_id))
    stored = await world.only(ArsredovisningSubmission)
    assert (stored.status, stored.archive_status) == ("error", "failed")
    assert "bucket is full" in (stored.error_message or "")
    assert world.client.lamna_in.calls == []

    # The retry takes the same row up again.
    bucket.on_upload = None
    result = await submit_arsredovisning(world.deps, world.params(version_id))
    assert (result["outcome"], result["submissionId"]) == ("uploaded", str(stored.id))  # type: ignore[typeddict-item]
    assert (await world.only(ArsredovisningSubmission)).error_message is None

  async def test_a_failed_kontrollera_marks_the_attempt_and_raises(self, world: World) -> None:
    await world.accept()
    world.client.kontrollera.answer = RuntimeError("nere")
    with pytest.raises(RuntimeError, match="nere"):
      await submit_arsredovisning(world.deps, world.params(await world.version()))
    stored = await world.only(ArsredovisningSubmission)
    assert (stored.status, stored.error_message) == ("error", "nere")

  async def test_takes_up_a_stopped_kontrollera_once_the_warnings_are_accepted(self, world: World) -> None:
    await world.accept()
    version_id = await world.version()
    warning = {"kod": "1", "text": "Varning", "typ": "warn", "tekniskinformation": None}
    world.client.kontrollera.answer = {"orgnr": ORGNR, "utfall": [warning]}
    stopped = await submit_arsredovisning(world.deps, world.params(version_id))
    stored = await world.only(ArsredovisningSubmission)
    assert stopped == {"outcome": "kontrollera_stopped", "submissionId": str(stored.id), "utfall": [warning]}
    assert (stored.status, stored.kontrollera_utfall) == ("kontrollerad", [warning])
    assert world.client.lamna_in.calls == []

    result = await submit_arsredovisning(world.deps, world.params(version_id, ignore_warnings=True))
    assert result["outcome"] == "uploaded"
    assert (result["submissionId"], result["utfall"]) == (str(stored.id), [warning])

  async def test_an_error_of_kontrollera_cannot_be_ignored(self, world: World) -> None:
    await world.accept()
    world.client.kontrollera.answer = {"orgnr": ORGNR, "utfall": [{"kod": "2", "text": "Fel", "typ": "ERROR", "tekniskinformation": None}]}
    result = await submit_arsredovisning(world.deps, world.params(await world.version(), ignore_warnings=True))
    assert result["outcome"] == "kontrollera_stopped"

  async def test_an_upload_stands_when_the_subscription_fails(self, world: World) -> None:
    await world.accept()
    world.client.create_subscription.answer = RuntimeError("nere")
    result = await submit_arsredovisning(world.deps, world.params(await world.version()))
    assert result["outcome"] == "uploaded"
    assert "relying on polling fallback" in world.log.calls["warn"][0][0]
    assert await world.rows(BolagsverketSubscription) == []

  async def test_the_error_carries_a_stable_code(self) -> None:
    error = BolagsverketSubmissionError("BOLAGSVERKET_SUBMISSION_EXISTS", "exists", {"submission_id": "sub-1"})
    assert (error.code, error.details) == ("BOLAGSVERKET_SUBMISSION_EXISTS", {"submission_id": "sub-1"})


class TestTheRevisorPackage:
  """kompletteras and the separate revisionsberättelse (API 2.1)."""

  async def test_picks_the_handling_type_from_the_pateckning(self) -> None:
    pateckning: dict[str, Any] = {"required": True, "revisionsbolag": None, "opinion": "unmodified", "revisorer": []}
    assert arsredovisning_handling_typ({}) == "arsredovisning_komplett"
    assert arsredovisning_handling_typ({"revisorspateckning": None}) == "arsredovisning_komplett"
    assert arsredovisning_handling_typ({"revisorspateckning": pateckning}) == "arsredovisning_kompletteras"
    assert arsredovisning_handling_typ({"revisorspateckning": pateckning | {"required": False}}) == "arsredovisning_komplett"
    listed = pateckning | {"required": False, "revisorer": [{"first_name": "Rita", "last_name": "Revisor"}]}
    assert arsredovisning_handling_typ({"revisorspateckning": listed}) == "arsredovisning_kompletteras"

  async def test_uploads_an_audited_arsredovisning_as_kompletteras_and_tells_the_revisor(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.accept()
    version_id = await world.version(KARL, RITA)
    # Edited after the påteckning: the filing carries what the revisor's slot froze.
    await world.add(AnnualReportProfile(**world.owner, auditor_report_required=True, auditor_firm_name="Annan byrå AB", auditor_opinion="modified"))
    checked: list[Any] = []
    run_preflight_checks = submission_service.run_preflight_checks

    def recorded(ixbrl: Any) -> Any:
      checked.append(ixbrl)
      return run_preflight_checks(ixbrl)

    monkeypatch.setattr(submission_service, "run_preflight_checks", recorded)
    result = await submit_arsredovisning(world.deps, world.params(version_id, notifiering_epost=["rita@revisor.se"]))
    assert result["outcome"] == "uploaded"
    assert result["handlingTyp"] == "arsredovisning_kompletteras"
    (ixbrl,) = checked
    assert [signer["last_name"] for signer in ixbrl["underskrifter"]["signers"]] == ["Karlsson"]
    pateckning = ixbrl["revisorspateckning"]
    assert (pateckning["required"], pateckning["opinion"], pateckning["revisionsbolag"]) == (True, "unmodified", None)
    (revisor,) = pateckning["revisorer"]
    assert (revisor["first_name"], revisor["last_name"], revisor["titel"]) == ("Rita", "Revisor", "Auktoriserad revisor")
    assert revisor["signed_date"] == "2026-02-21"
    assert world.client.kontrollera.last[2] == "arsredovisning_kompletteras"
    sent = world.client.lamna_in.calls[0][1]
    assert (sent["typ"], sent["notifiering_epostadresser"], sent["epostadresser"]) == (
      "arsredovisning_kompletteras",
      ["rita@revisor.se"],
      ["anna@example.com"],
    )
    assert (await world.only(AnnualReportVersion)).status == "filed"

  async def test_recognises_a_revisionsberattelse_and_refuses_anything_else(self) -> None:
    assert inspect_revisionsberattelse(RB_XHTML) == ("se-ar-rar-2020-12-01", "2020-12-01")
    arsredovisning = RB_XHTML.replace("se/fr/ar/rar/2020-12-01/se-ar-rar-2020-12-01.xsd", "se/fr/gaap/k2-all/ab/risbs/2024-09-12/se-k2-ab-risbs-2024-09-12.xsd")
    assert arsredovisning != RB_XHTML
    too_big = RB_XHTML + " " * (5 * 1024 * 1024)
    for refused in (arsredovisning, "not a document", "", too_big, RB_XHTML.replace("ix:header", "header"), RB_XHTML.replace("<html", "<xml")):
      with pytest.raises(BolagsverketSubmissionError) as raised:
        inspect_revisionsberattelse(refused)
      assert (raised.value.code, raised.value.details) == ("BOLAGSVERKET_RB_INVALID_FILE", {"bytes": len(refused.encode())})

  async def test_refuses_a_revisionsberattelse_before_the_arsredovisning_went_up_kompletteras(self, world: World) -> None:
    await world.submission("uploaded")  # komplett
    await world.submission("unknown", handling_typ="arsredovisning_kompletteras")
    assert (await world.rb_refused()).code == "BOLAGSVERKET_RB_NO_ARSREDOVISNING"

  async def test_refuses_a_second_revisionsberattelse_while_one_is_open(self, world: World) -> None:
    await world.submission("inkommen", handling_typ="arsredovisning_kompletteras")
    open_id = await world.submission("uploaded", handling_typ="revisionsberattelse")
    error = await world.rb_refused()
    assert (error.code, error.details) == ("BOLAGSVERKET_SUBMISSION_EXISTS", {"submission_id": str(open_id), "status": "uploaded"})

  async def test_asks_for_the_avtalstext_before_anything_is_sent(self, world: World) -> None:
    await world.submission("uploaded", handling_typ="arsredovisning_kompletteras")
    result = await submit_revisionsberattelse(world.deps, world.rb_params())
    assert result["outcome"] == "avtal_required"
    assert world.client.kontrollera.calls == []

  async def test_uploads_the_revisors_file_signed_by_the_revisor_archived_first(self, world: World, bucket: FakeBucket) -> None:
    await world.accept()
    version_id = await world.version()
    await world.submission("inkommen", handling_typ="arsredovisning_kompletteras", annual_report_version_id=version_id)
    result = await submit_revisionsberattelse(world.deps, world.rb_params())
    assert result["outcome"] == "uploaded"
    assert result["handlingTyp"] == "revisionsberattelse"
    stored = await world.session.get_one(ArsredovisningSubmission, UUID(result["submissionId"]))
    assert (stored.handling_typ, stored.entry_point, stored.taxonomy_version) == ("revisionsberattelse", "se-ar-rar-2020-12-01", "2020-12-01")
    assert stored.annual_report_version_id == version_id
    digest = hashlib.sha256(RB_XHTML.encode()).hexdigest()
    assert stored.request_key == hashlib.sha256(f"{world.company_id}:{world.period_id}:test:revisionsberattelse:{digest}".encode()).hexdigest()

    _, file_base64, typ = world.client.kontrollera.last
    assert (base64.b64decode(file_base64).decode(), typ) == (RB_XHTML, "revisionsberattelse")
    sent = world.client.lamna_in.calls[0][1]
    assert (sent["typ"], sent["undertecknare"], sent["epostadresser"]) == ("revisionsberattelse", "197501019876", ["rita@revisor.se"])
    assert sent["notifiering_epostadresser"] == ["anna@example.com"]
    name = await world.session.scalar(text("SELECT file_name FROM document_attachments WHERE id = :id"), {"id": stored.dokument_id})
    assert name == "revisionsberattelse-2025-12-31-inlamnad.xhtml"
    # The version is the årsredovisning's, and stays as it is.
    assert (await world.only(AnnualReportVersion)).status == "signed"
    assert world.arelle.calls == [((RB_XHTML,), {"filename": "revisionsberattelse.xhtml"})]
    run = await world.only(AnnualReportValidationRun)
    assert (run.version_id, run.validation_layer, run.status, run.artifact_hash) == (version_id, "arelle", "passed", digest)

  @pytest.mark.parametrize(("status", "code"), [("failed", "BOLAGSVERKET_RB_ARELLE_FAILED"), ("unavailable", "BOLAGSVERKET_ARELLE_UNAVAILABLE")])
  async def test_arelle_stops_a_revisionsberattelse_before_anything_is_sent(self, world: World, bucket: FakeBucket, status: str, code: str) -> None:
    issues = [{"code": "xbrl.5.2.5.2", "severity": "error", "message": "Invalid fact"}]
    world.arelle.answer = {"status": status, "validator_version": "test", "issues": issues}
    version_id = await world.version()
    await world.submission("inkommen", handling_typ="arsredovisning_kompletteras", annual_report_version_id=version_id)
    error = await world.rb_refused()
    assert (error.code, error.details) == (code, {"issues": issues})
    assert (await world.only(AnnualReportValidationRun)).status == status
    client = world.client
    assert [client.create_inlamning_token.calls, client.kontrollera.calls, client.lamna_in.calls] == [[], [], []]
    assert bucket.calls["upload"] == []

  async def test_moves_both_handlings_of_a_case_and_notifies_once(self, world: World) -> None:
    await world.accept()
    version_id = await world.version()
    filed = await submit_arsredovisning(world.deps, world.params(version_id))
    assert filed["outcome"] == "uploaded"
    audit_report = await world.submission(
      "inkommen", handling_typ="revisionsberattelse", idnummer="49680", annual_report_version_id=version_id, created_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    world.emitted.events.clear()
    registered = message("arsred_registrerad", ("arsredovisning", "49679"), ("revisionsberattelse", "49680"), ("annat", "1"))
    await apply_handelse(world.session, registered, [str(world.company_id)])
    assert [(kind.removeprefix("arsredovisning."), payload.submission_id) for kind, payload in world.emitted.events] == [
      ("status_changed", filed["submissionId"]),
      ("registered", filed["submissionId"]),
      ("status_changed", str(audit_report)),
    ]
    assert {row.status for row in await world.rows(ArsredovisningSubmission)} == {"registrerad"}
    assert (await world.only(AnnualReportVersion)).status == "registered"


class TestTenancy:
  """The policies' "own company" as the company scope and the write paths keep it (PLAN 4.2)."""

  @pytest.mark.parametrize("model", [ArsredovisningSubmission, BolagsverketAvtalAcceptance, BolagsverketSubscription])
  async def test_another_company_cannot_read_change_or_add_a_row(self, world: World, make_world: Callable[..., Any], model: Any) -> None:
    await world.submission("draft")
    await world.accept()
    await world.subscribe()
    outsider: World = await make_world()
    row = await world.only(model)
    copy = model(**{column.key: getattr(row, column.key) for column in model.__table__.columns if column.key != "id"})
    async with company_scope(world.session, outsider.user_id, outsider.company_id):
      assert (await world.session.scalars(select(model.id))).all() == []
      changed = await world.session.execute(update(model).values(user_id=outsider.user_id).returning(model.id))
      assert changed.all() == []
      with pytest.raises(CrossTenantWriteError):
        async with world.session.begin_nested():
          world.session.add(copy)
    async with company_scope(world.session, world.user_id, world.company_id):
      assert (await world.session.scalars(select(model.id))).all() == [row.id]

  async def test_nothing_deletes_a_subscription(self) -> None:
    assert files_that("delete", BolagsverketSubscription) == set()

  async def test_a_member_files_within_the_company_scope(self, world: World) -> None:
    await world.accept()
    version_id = await world.version()
    async with company_scope(world.session, world.user_id, world.company_id):
      result = await submit_arsredovisning(world.deps, world.params(version_id))
    assert result["outcome"] == "uploaded"
