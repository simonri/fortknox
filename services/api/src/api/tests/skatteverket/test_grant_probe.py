"""Port of src/extensions/general/skatteverket/__tests__/grant-probe.test.ts on real connection and audit rows. The ombudsregister
decides when it answers, and a grant counts when it was signed on or after the company's own opt-in, or earlier for a company that
proved the number with BankID. The read services speak only when the register cannot, and can deny but never grant."""

from collections.abc import Awaitable
from datetime import datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.common import logger
from api.skatteverket import grant_probe
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.grant_probe import (
  GRANT_ACTIVE_REFUSAL,
  GrantProbeResult,
  RegistryProbe,
  grant_refusal_is_new,
  probe_company_grants,
  probe_via_ombudsregister,
  record_grant_refusal,
)
from api.skatteverket.ombud_client import OmbudGrantClaim
from api.tests.salary.conftest import rename_table
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ORG = "165560000000"
TODAY = "2026-09-01"
REGISTER = "/ombud/autentisieratOmbud"
OPTED_IN_NOVEMBER = "2026-11-09T14:43:38+00:00"


def post(roll: str, description: str, signed: str = "2026-07-19", until: str | None = None) -> dict[str, str]:
  grant = {"huvudman": ORG, "roll": roll, "rollbeskrivning": description, "ombud": "165590000000", "giltigFrom": signed}
  return grant if until is None else {**grant, "giltigTom": until}


def skol(signed: str = "2026-07-19", until: str | None = None) -> dict[str, str]:
  return post("skol", "Skattekonto, bara läsbehörighet", signed, until)


def moms(signed: str = "2026-07-19", until: str | None = None) -> dict[str, str]:
  return post("momsdeklaration_ombud", "Momsdeklaration, ombud", signed, until)


class Probe:
  """One company on ORG, asking on the system credentials."""

  def __init__(self, world: World, company_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    self.world = world
    self.session = world.session
    self.company_id = company_id
    self.monkeypatch = monkeypatch

  async def opt_in(self, *state: str, created_at: str = "2026-07-01T10:00:00+00:00", org_number: str = ORG) -> None:
    """The connection row, made (by the deep link or Verifiera) before the grants were signed unless said otherwise."""
    await self.world.connection(self.company_id, org_number, *state, created_at=created_at)

  async def proven(self, endpoint: str, day: str) -> None:
    await self.world.own_read(self.company_id, ORG, endpoint, on=f"{day}T12:00:00+00:00")

  def registry(self, *posts: dict[str, str]) -> None:
    self.world.skv.on(REGISTER, answer(list(posts)))

  def services(self, saldo: Any, utkast: Any) -> None:
    """The register is down; the read services answer."""
    self.world.skv.on(REGISTER, answer("down", 503))
    self.world.skv.on("/saldo", saldo)
    self.world.skv.on("/utkast/", utkast)

  async def run(self, user_id: str | None = None) -> GrantProbeResult:
    return await probe_company_grants(self.session, self.company_id, ORG, user_id)

  async def ask(self, *posts: dict[str, str], opt_in_day: str = "2024-12-01", proof: str | None = None) -> RegistryProbe:
    """The register alone, on TODAY."""
    self.registry(*posts)
    claim = OmbudGrantClaim(opt_in_day, {"lasombud": proof, "moms_ombud": None})
    result = await probe_via_ombudsregister(self.session, ORG, claim, SkvAuditActor(self.company_id, None), TODAY)
    assert isinstance(result, RegistryProbe)
    return result

  async def row(self) -> dict[str, Any]:
    return await self.world.connection_row(self.company_id)

  async def has_row(self) -> bool:
    result = await self.session.execute(text("SELECT 1 FROM skatteverket_company_connections WHERE company_id = :c"), {"c": self.company_id})
    return result.first() is not None

  async def fails(self, work: Awaitable[Any], message: str) -> None:
    with pytest.raises(Exception, match=message):
      async with self.session.begin_nested():
        await work

  def at(self, instant: str) -> None:
    now, real = datetime.fromisoformat(instant), grant_probe.today_iso_stockholm
    self.monkeypatch.setattr(grant_probe, "today_iso_stockholm", lambda moment=None: real(moment or now))


@pytest_asyncio.fixture
async def probe(world: World, monkeypatch: pytest.MonkeyPatch) -> Probe:
  world.system_auth("on")
  return Probe(world, await world.company(ORG[2:]), monkeypatch)


def verdicts(result: GrantProbeResult | RegistryProbe) -> tuple[str, str]:
  return result.lasombud.status, result.moms_ombud.status


def reasons(result: GrantProbeResult | RegistryProbe) -> tuple[str | None, str | None]:
  return result.lasombud.reason, result.moms_ombud.reason


BOTH_PREDATE = ("predates_opt_in", "predates_opt_in")


class TestTheRegister:
  async def test_grants_both_roles_active_today_in_one_system_call(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending")
    probe.registry(skol(), moms(until=""))
    result = await probe.run()
    assert (result.source, verdicts(result)) == ("registry", ("granted", "granted"))
    [call] = probe.world.skv.calls
    assert (call.method, call.path, call.query) == ("GET", f"/behorighet/ombudshantering/v2{REGISTER}", {"huvudman": ORG})
    assert call.headers["Accept"] == "application/json"
    # Nobody asked: audited against the company as a system call.
    [audited] = await probe.world.audit(probe.company_id)
    assert (audited["endpoint"], audited["user_id"], audited["ag_registered_id"], audited["auth_mode"], audited["outcome"]) == (
      "ombud/autentisieratOmbud",
      None,
      ORG,
      "system",
      "ok",
    )

  async def test_denies_the_role_it_does_not_list_and_names_the_ones_it_does(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending")
    probe.registry(skol(), post("DEKL", "Deklarationsombud"))
    result = await probe.run()
    assert verdicts(result) == ("granted", "denied")
    assert "skol, DEKL" in (result.moms_ombud.detail or "")
    row = await probe.row()
    assert (row["lasombud_status"], row["moms_ombud_status"], row["last_error"]) == ("granted", "denied", None)

  async def test_an_empty_answer_denies_both(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending")
    probe.registry()
    result = await probe.run()
    assert (result.source, verdicts(result)) == ("registry", ("denied", "denied"))

  @pytest.mark.parametrize(
    ("signed", "until", "status"),
    [("2026-12-01", None, "denied"), ("2025-01-01", "2026-08-31", "denied"), ("2025-01-01", "2026-09-01", "granted")],
    ids=["not yet", "expired", "on its last day"],
  )
  async def test_only_a_grant_active_today_counts(self, probe: Probe, signed: str, until: str | None, status: str) -> None:
    assert (await probe.ask(skol(signed, until))).lasombud.status == status

  async def test_a_404_is_a_transport_fault_and_never_a_denial(self, probe: Probe) -> None:
    await probe.opt_in()
    probe.services(answer({}), answer({}))
    probe.world.skv.on(REGISTER, answer({"message": "Not found"}, 404))
    result = await probe.run()
    # The read proves access but not the signing day: never a grant.
    assert (result.source, result.lasombud.status) == ("service", "error")
    assert "OBR_HTTP_ERROR" in (result.lasombud.detail or "")

  async def test_roles_it_cannot_name_are_an_error_and_never_a_denial(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending")
    probe.registry(post("ZZ1", "Läsombud, juridisk person"), post("ZZ2", "Ombud för momsdeklaration"))
    result = await probe.run()
    assert (result.source, verdicts(result)) == ("registry", ("error", "error"))
    assert "ZZ1, ZZ2" in (result.lasombud.detail or "")
    assert (await probe.row())["last_error"]

  async def test_a_403_is_our_scope_or_avtal_and_never_the_companys_denial(self, probe: Probe) -> None:
    await probe.opt_in()
    probe.services(answer({}), answer({}))
    probe.world.skv.on(REGISTER, answer("nej", 403))
    result = await probe.run()
    assert (result.source, result.lasombud.status) == ("service", "error")
    assert "OBR_FORBIDDEN" in (result.lasombud.detail or "")
    assert len(probe.world.skv.calls) == 3


class TestTheSwedishDay:
  """00:30 on 1 January in Sweden, still 31 December in UTC."""

  NIGHT = "2026-12-31T23:30:00+00:00"

  async def test_a_first_verifiera_opts_in_on_the_new_years_first_day(self, probe: Probe) -> None:
    probe.at(self.NIGHT)
    probe.registry(skol("2027-01-01"))
    assert (await probe.run()).lasombud.status == "granted"

  async def test_an_opt_in_is_dated_on_the_swedish_day(self, probe: Probe) -> None:
    probe.at(self.NIGHT)
    await probe.opt_in(created_at=self.NIGHT)
    probe.registry(skol("2026-12-31"))
    result = await probe.run()
    assert (result.lasombud.status, result.lasombud.reason) == ("denied", "predates_opt_in")

  async def test_the_service_probe_asks_for_the_swedish_moms_period(self, probe: Probe) -> None:
    probe.at(self.NIGHT)
    probe.services(answer({}), answer({}))
    await probe.run()
    assert [call.path.rsplit("/", 1)[1] for call in probe.world.skv.to("/utkast/")] == ["202701"]


class TestTheOptIn:
  async def test_a_grant_signed_before_it_is_denied_with_the_reason(self, probe: Probe) -> None:
    result = await probe.ask(skol("2026-05-10"), opt_in_day="2026-08-20")
    assert (result.lasombud.status, result.lasombud.reason) == ("denied", "predates_opt_in")
    assert "2026-05-10" in (result.lasombud.detail or "")
    # A role never granted is a plain denial.
    assert (result.moms_ombud.status, result.moms_ombud.reason) == ("denied", None)

  async def test_a_grant_signed_the_same_day_counts_and_a_newer_one_wins(self, probe: Probe) -> None:
    assert (await probe.ask(skol("2026-08-20"), opt_in_day="2026-08-20")).lasombud.status == "granted"
    assert (await probe.ask(skol("2025-02-01"), skol("2026-08-21"), opt_in_day="2026-08-20")).lasombud.status == "granted"

  async def test_a_first_verifiera_opts_in_today(self, probe: Probe) -> None:
    probe.registry(skol("2026-01-15"))
    result = await probe.run()
    assert (result.lasombud.status, result.lasombud.reason) == ("denied", "predates_opt_in")
    assert (await probe.row())["last_probe_detail"]["lasombud"]["reason"] == "predates_opt_in"

  async def test_an_unreadable_connection_stops_the_probe(self, probe: Probe) -> None:
    await probe.opt_in()
    await rename_table(probe.session, "skatteverket_company_connections")
    await probe.fails(probe.run(), "read failed")
    assert probe.world.skv.calls == []

  async def test_a_row_for_another_number_opts_in_today_for_this_one(self, probe: Probe) -> None:
    await probe.opt_in(org_number="165599999999", created_at="2025-01-01T00:00:00+00:00")
    probe.registry(skol("2026-01-15"))
    assert (await probe.run()).lasombud.status == "denied"


class TestBankIdProof:
  """crm#1762: appointed at Skatteverket on 19 July, connected here only on 9 November. Skatteverket refuses to sign a grant that
  already stands, so "sign again" was a loop."""

  async def test_a_proven_company_keeps_the_grants_it_signed_before(self, probe: Probe) -> None:
    await probe.opt_in("denied", "denied", "pending", created_at=OPTED_IN_NOVEMBER)
    await probe.proven("skattekonto/saldo", "2026-11-09")
    await probe.proven("inlamnat", "2026-11-09")
    probe.registry(skol(), moms())
    result = await probe.run(str(probe.world.user.id))
    assert (verdicts(result), reasons(result)) == (("granted", "granted"), (None, None))
    row = await probe.row()
    assert (row["status"], row["lasombud_status"], row["moms_ombud_status"]) == ("verified", "granted", "granted")
    assert not any("reason" in detail for detail in row["last_probe_detail"].values() if isinstance(detail, dict))

  async def test_a_tenant_that_typed_the_number_inherits_nothing(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending", created_at=OPTED_IN_NOVEMBER)
    probe.registry(skol(), moms())
    result = await probe.run()
    assert (verdicts(result), reasons(result)) == (("denied", "denied"), BOTH_PREDATE)
    assert "inget BankID-bevis sedan dess" in (result.lasombud.detail or "")

  async def test_a_proof_older_than_the_grant_says_nothing_about_it(self, probe: Probe) -> None:
    """A seller, or an accountant who left. Opted in within 30 days of the proof: only its age against the grant fails it."""
    await probe.opt_in("unknown", "unknown", "pending", created_at="2026-08-01T08:00:00+00:00")
    await probe.proven("skattekonto/saldo", "2026-07-18")
    await probe.proven("inlamnat", "2026-07-18")
    probe.registry(skol(), moms())
    result = await probe.run()
    assert (verdicts(result), reasons(result)) == (("denied", "denied"), BOTH_PREDATE)

  async def test_a_proof_on_the_signing_day_counts(self, probe: Probe) -> None:
    assert (await probe.ask(skol(), opt_in_day="2026-08-01", proof="2026-07-19")).lasombud.status == "granted"

  async def test_a_proof_more_than_30_days_before_the_opt_in_speaks_for_nobody_now(self, probe: Probe) -> None:
    result = await probe.ask(skol(), opt_in_day="2026-11-09", proof="2026-08-15")
    assert (result.lasombud.status, result.lasombud.reason) == ("denied", "predates_opt_in")

  async def test_a_skattekonto_proof_counts_for_lasombud_only(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending", created_at=OPTED_IN_NOVEMBER)
    await probe.proven("skattekonto/saldo", "2026-11-09")
    probe.registry(skol(), moms())
    result = await probe.run()
    assert (verdicts(result), reasons(result)) == (("granted", "denied"), (None, "predates_opt_in"))

  async def test_a_grant_the_register_does_not_list_is_still_missing(self, probe: Probe) -> None:
    result = await probe.ask(skol(), opt_in_day="2026-11-09", proof="2026-11-09")
    assert (verdicts(result), reasons(result)) == (("granted", "denied"), (None, None))

  async def test_an_unreadable_proof_stops_the_probe(self, probe: Probe) -> None:
    await probe.opt_in()
    await rename_table(probe.session, "skatteverket_api_audit_log")
    await probe.fails(probe.run(), "skatteverket_api_audit_log")
    assert probe.world.skv.calls == []
    assert (await probe.row())["last_probe_at"] is None


class TestTheReadServices:
  async def test_answers_never_grant_without_a_signing_day(self, probe: Probe) -> None:
    await probe.opt_in("unknown", "unknown", "pending")
    probe.services(answer({}), answer({}))
    result = await probe.run()
    assert (result.source, verdicts(result)) == ("service", ("error", "error"))
    detail = result.lasombud.detail or ""
    assert "signeringsdag okänd" in detail
    assert "ombudsregister otillgängligt" in detail
    assert {row["auth_mode"] for row in await probe.world.audit(probe.company_id)} == {"system"}

  async def test_the_detail_carries_the_status_answered(self, probe: Probe) -> None:
    probe.services(answer("", 204), answer({}))
    result = await probe.run()
    assert (result.lasombud.status, (result.lasombud.detail or "")[:3], (result.moms_ombud.detail or "")[:3]) == ("error", "204", "200")

  async def test_no_skattekonto_and_no_draft_prove_access_only(self, probe: Probe) -> None:
    probe.services(answer({"felkod": 3}, 400), answer("", 404))
    result = await probe.run()
    assert verdicts(result) == ("error", "error")
    assert "felkod 3" in (result.lasombud.detail or "")
    assert (result.moms_ombud.detail or "").startswith("404")

  async def test_a_refusal_for_the_company_denies(self, probe: Probe) -> None:
    probe.services(answer("saknas", 403), answer("saknas", 403))
    assert verdicts(await probe.run()) == ("denied", "denied")

  async def test_a_transient_failure_never_denies(self, probe: Probe) -> None:
    probe.services(answer("", 429), httpx.ConnectError("fetch failed"))
    assert verdicts(await probe.run()) == ("error", "error")
    assert (await probe.row())["last_error"]

  async def test_the_outcome_is_stored_and_every_call_names_who_asked(self, probe: Probe) -> None:
    probe.services(answer({}), answer("", 404))
    await probe.run(str(probe.world.user.id))
    audited = await probe.world.audit(probe.company_id)
    assert {row["user_id"] for row in audited} == {probe.world.user.id}
    assert {row["ag_registered_id"] for row in audited} == {ORG}
    # A 404 is "no draft" on /utkast alone, and no fault.
    assert sorted((row["endpoint"], row["outcome"]) for row in audited) == [
      ("ombud/autentisieratOmbud", "skv_error"),
      ("system-connection/verify/lasombud", "ok"),
      ("system-connection/verify/moms_ombud", "ok"),
    ]
    row = await probe.row()
    assert (row["org_number"], row["created_by"], row["lasombud_status"], row["moms_ombud_status"]) == (ORG, probe.world.user.id, "error", "error")
    assert "signeringsdag okänd" in row["last_error"]


class TestARefusedSystemRead:
  """#115: the register is asked before the grant is touched."""

  @pytest.fixture(autouse=True)
  def every_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests log errors only.
    monkeypatch.setattr(logger, "_should_log", lambda _level: True)

  async def test_withdrawn_there_denies_that_behorighet_alone(self, probe: Probe) -> None:
    await probe.opt_in()
    probe.registry(skol())
    assert await record_grant_refusal(probe.session, probe.company_id, "moms_ombud") == "withdrawn"
    assert [(call.path.endswith(REGISTER), call.query) for call in probe.world.skv.calls] == [(True, {"huvudman": ORG})]
    row = await probe.row()
    assert (row["lasombud_status"], row["moms_ombud_status"], row["last_error"]) == ("granted", "denied", "OMBUD_GRANT_MISSING")
    assert probe.world.log.of("error") == []

  async def test_still_listed_keeps_the_grant_and_warns_once(self, probe: Probe) -> None:
    await probe.opt_in()
    probe.registry(skol())
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "active"
    row = await probe.row()
    assert (row["status"], row["lasombud_status"], row["last_error"]) == ("verified", "granted", GRANT_ACTIVE_REFUSAL)
    assert len(self.reported(probe)) == 1
    assert probe.company_id in str(self.reported(probe))
    assert "lasombud" in str(self.reported(probe))
    # The next hourly run finds it recorded: nothing is written or reported again.
    await probe.session.execute(text("UPDATE skatteverket_company_connections SET last_probe_at = '2026-08-01' WHERE company_id = :c"), {"c": probe.company_id})
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "active"
    assert (await probe.row())["last_probe_at"].date().isoformat() == "2026-08-01"
    assert len(self.reported(probe)) == 1
    assert probe.world.log.of("error") == []

  @staticmethod
  def reported(probe: Probe) -> list[Any]:
    return [line for line in probe.world.log.of("warning") if "grant the ombudsregister lists" in str(line)]

  async def test_a_refusal_is_news_once_per_stored_state(self) -> None:
    # Another probe result replaced the state: the next refusal is reported again.
    assert [grant_refusal_is_new(state) for state in (None, "OMBUD_GRANT_MISSING", "SKV_403_GRANT_ACTIVE")] == [True, True, False]

  async def test_an_unreachable_register_changes_nothing(self, probe: Probe) -> None:
    await probe.opt_in()
    # No read probe stands in for it: an unexpected call would fail the test.
    probe.world.skv.on(REGISTER, answer("down", 503))
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "unverified"
    assert len(probe.world.skv.calls) == 1
    assert (await probe.row())["last_probe_at"] is None

  async def test_a_role_it_cannot_name_changes_nothing(self, probe: Probe) -> None:
    await probe.opt_in()
    probe.registry(post("ZZ1", "Okänd roll"))
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "unverified"
    assert (await probe.row())["last_probe_at"] is None

  async def test_a_proven_grant_from_before_the_opt_in_stays_active(self, probe: Probe) -> None:
    await probe.opt_in(created_at=OPTED_IN_NOVEMBER)
    await probe.proven("skattekonto/saldo", "2026-11-09")
    probe.registry(skol())
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "active"
    row = await probe.row()
    assert (row["lasombud_status"], row["last_error"]) == ("granted", GRANT_ACTIVE_REFUSAL)

  async def test_an_unreadable_proof_changes_nothing_and_asks_nothing(self, probe: Probe) -> None:
    await probe.opt_in()
    await rename_table(probe.session, "skatteverket_api_audit_log")
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "unverified"
    assert probe.world.skv.calls == []
    assert (await probe.row())["last_probe_at"] is None

  async def test_without_a_connection_row_nothing_is_asked(self, probe: Probe) -> None:
    assert await record_grant_refusal(probe.session, probe.company_id, "lasombud") == "unverified"
    assert probe.world.skv.calls == []
    assert not await probe.has_row()
