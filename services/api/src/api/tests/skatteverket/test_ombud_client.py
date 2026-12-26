"""Port of src/extensions/general/skatteverket/__tests__/ombud-client.test.ts. The TS mocked the transport: here the real one runs on
the stub system credentials, Skatteverket is faked at the HTTP call and the audit rows are read back."""

import json
from datetime import datetime
from typing import Any

import pytest
import pytest_asyncio
from api.skatteverket.api_client import SkatteverketAuthError
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.ombud_client import (
  Behorighetspost,
  HuvudmanGrantSummary,
  OmbudApiError,
  OmbudGrantClaim,
  UtseOmbudDeepLink,
  classify_ombud_role,
  create_utse_ombud_deep_link,
  get_ombud_api_base_url,
  get_ombud_role_descriptions,
  grant_counts_for,
  grant_predates_opt_in,
  is_allowed_deep_link_url,
  is_grant_active,
  list_ombud_grants,
  normalize_huvudman,
  summarize_grants,
)
from api.tests.skatteverket.world import World, answer

ORG = "165560000000"
BASE = "/behorighet/ombudshantering/v2"
REGISTER = "/ombud/autentisieratOmbud"
DEEP_LINK = "/djuplank/utseombud"
LINK = "https://sso.skatteverket.se/ombud?x=1"
SKOL_POST = {"huvudman": ORG, "roll": "skol", "rollbeskrivning": "Skattekonto, bara läsbehörighet", "giltigFrom": "2026-01-01"}
SKOL_GRANT = Behorighetspost(ORG, "skol", "2026-01-01", rollbeskrivning="Skattekonto, bara läsbehörighet")


@pytest.fixture(autouse=True)
def _settings(world: World) -> None:
  world.system_auth("on")
  world.configure(
    SKATTEVERKET_API_BASE_URL="https://api.test.skatteverket.se/momsdeklaration/v1",
    SKATTEVERKET_OMBUD_API_BASE_URL="",
    SKATTEVERKET_OMBUD_ROLL_LASOMBUD="",
    SKATTEVERKET_OMBUD_ROLL_MOMS="",
    CONNECTOR_KEY="",
  )


@pytest_asyncio.fixture
async def actor(world: World) -> SkvAuditActor:
  return SkvAuditActor(await world.company(ORG[2:]), str(world.user.id))


async def audited(world: World, actor: SkvAuditActor) -> list[tuple[Any, ...]]:
  rows = await world.audit(actor.company_id)
  return [(r["endpoint"], str(r["user_id"]), r["ag_registered_id"], r["outcome"], r["auth_mode"]) for r in rows]


class TestBaseUrl:
  def test_follows_the_skv_environment_and_honours_the_override(self, world: World) -> None:
    assert get_ombud_api_base_url() == f"https://api.test.skatteverket.se{BASE}"
    world.configure(SKATTEVERKET_API_BASE_URL="https://api.skatteverket.se/momsdeklaration/v1")
    assert get_ombud_api_base_url() == f"https://api.skatteverket.se{BASE}"
    world.configure(SKATTEVERKET_OMBUD_API_BASE_URL="https://example.test/obr/")
    assert get_ombud_api_base_url() == "https://example.test/obr"


class TestClassifyOmbudRole:
  # The TS also passed rollbeskrivning; the port takes the code alone, so a description cannot decide.
  def test_matches_the_exact_code(self) -> None:
    assert classify_ombud_role("skol") == "lasombud"
    assert classify_ombud_role("momsdeklaration_ombud") == "moms_ombud"
    for other in ("X1", "X2", "X3", "X5", "SKOL", "momsdeklaration"):
      assert classify_ombud_role(other) is None

  def test_a_blank_override_falls_back_to_the_default_code(self, world: World) -> None:
    world.configure(SKATTEVERKET_OMBUD_ROLL_LASOMBUD="  ")
    assert classify_ombud_role("skol") == "lasombud"


@pytest.mark.asyncio
class TestListOmbudGrants:
  async def test_accepts_a_bare_array_and_an_enveloped_list(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(REGISTER, answer([SKOL_POST]))
    assert await list_ombud_grants(world.session, "ombud_register") == [SKOL_GRANT]
    # The whole register belongs to no company: not audited in the company table.
    assert await audited(world, actor) == []

    world.skv.on(REGISTER, answer({"behorighetsposter": [SKOL_POST]}))
    assert await list_ombud_grants(world.session, actor, huvudman=ORG) == [SKOL_GRANT]
    assert [(c.path, c.query) for c in world.skv.calls] == [(f"{BASE}{REGISTER}", {}), (f"{BASE}{REGISTER}", {"huvudman": ORG})]
    # One company's grants: audited against that company.
    assert await audited(world, actor) == [("ombud/autentisieratOmbud", actor.user_id, ORG, "ok", "system")]

  async def test_a_company_call_answered_without_json_is_not_audited_as_ok(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(REGISTER, answer("<html>"))
    with pytest.raises(OmbudApiError) as refused:
      await list_ombud_grants(world.session, actor, huvudman=ORG)
    assert refused.value.code == "OBR_BAD_RESPONSE"
    [row] = await audited(world, actor)
    assert row[3] != "ok"

  async def test_404_raises_by_default_and_is_empty_only_with_empty_on_404(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(REGISTER, answer({"message": "Not found"}, 404))
    with pytest.raises(OmbudApiError) as refused:
      await list_ombud_grants(world.session, actor, huvudman=ORG)
    assert (refused.value.code, refused.value.status) == ("OBR_HTTP_ERROR", 404)
    assert await list_ombud_grants(world.session, "ombud_register", empty_on_404=True) == []

  @pytest.mark.parametrize(
    ("body", "status", "code"),
    [
      ({"nope": 1}, 200, "OBR_BAD_RESPONSE"),
      ([{**SKOL_POST, "giltigFrom": None}], 200, "OBR_BAD_RESPONSE"),
      ("boom", 500, "OBR_HTTP_ERROR"),
    ],
  )
  async def test_an_unparsable_body_and_other_http_errors_are_ombud_api_errors(self, world: World, body: Any, status: int, code: str) -> None:
    world.skv.on(REGISTER, answer(body, status))
    with pytest.raises(OmbudApiError) as refused:
      await list_ombud_grants(world.session, "ombud_register")
    assert refused.value.code == code
    assert refused.value.status == (500 if status == 500 else None)

  async def test_a_403_is_obr_forbidden_and_other_auth_errors_pass_through(self, world: World) -> None:
    world.skv.on(REGISTER, answer("nope", 403))
    with pytest.raises(OmbudApiError) as refused:
      await list_ombud_grants(world.session, "ombud_register")
    assert (refused.value.code, refused.value.status) == ("OBR_FORBIDDEN", 403)
    # Run-level, classified upstream.
    world.skv.on(REGISTER, answer("token", 401))
    with pytest.raises(SkatteverketAuthError) as auth:
      await list_ombud_grants(world.session, "ombud_register")
    assert auth.value.code == "SYSTEM_AUTH_FAILED"


@pytest.mark.asyncio
class TestRolesAndDeepLinks:
  @pytest.fixture(autouse=True)
  def _link(self, world: World) -> None:
    world.configure(SKATTEVERKET_OMBUD_ROLL_LASOMBUD="JLO")
    world.skv.on(DEEP_LINK, answer({"djuplank": LINK}))

  async def refusal(self, world: World, actor: SkvAuditActor) -> OmbudApiError:
    with pytest.raises(OmbudApiError) as refused:
      await create_utse_ombud_deep_link(world.session, ORG, actor, ["lasombud"])
    return refused.value

  async def test_get_ombud_role_descriptions_parses_the_roller_list(self, world: World, actor: SkvAuditActor) -> None:
    role = {"roll": "skol", "rollbeskrivning": "Skattekonto, bara läsbehörighet"}
    world.skv.on("/roller", answer({"roller": [role]}))
    assert await get_ombud_role_descriptions(world.session) == [role]
    assert [(c.path, c.query) for c in world.skv.calls] == [(f"{BASE}/roller", {})]
    assert await audited(world, actor) == []

  # accounted#18: 23:30 UTC is already the next day in Stockholm, in summer (UTC+2) and in winter (UTC+1).
  @pytest.mark.parametrize(
    ("instant", "expires_on"),
    [
      pytest.param("2026-07-01T23:30:00+00:00", "2026-07-23", id="summer"),
      pytest.param("2026-01-15T23:30:00+00:00", "2026-02-06", id="winter"),
    ],
  )
  async def test_the_expiry_is_three_weeks_from_the_swedish_day(self, world: World, actor: SkvAuditActor, instant: str, expires_on: str) -> None:
    link = await create_utse_ombud_deep_link(world.session, ORG, actor, ["lasombud"], now=datetime.fromisoformat(instant))
    assert link.expires_on == expires_on

  async def test_posts_the_overridden_codes_for_the_huvudman_and_returns_the_link(self, world: World, actor: SkvAuditActor) -> None:
    world.configure(SKATTEVERKET_OMBUD_ROLL_MOMS="MOMS")
    link = await create_utse_ombud_deep_link(world.session, ORG, actor, ["lasombud", "moms_ombud"], now=datetime.fromisoformat("2026-09-01T10:00:00+00:00"))
    assert link == UtseOmbudDeepLink(LINK, {"lasombud": "JLO", "moms_ombud": "MOMS"}, "2026-09-22")
    [call] = world.skv.calls
    assert (call.method, call.path) == ("POST", f"{BASE}{REGISTER}/huvudman/{ORG}{DEEP_LINK}")
    assert call.body is not None
    assert json.loads(call.body) == {"ombudsroller": ["JLO", "MOMS"]}
    assert call.headers["Accept"] == "application/json"
    assert await audited(world, actor) == [("system-connection/deeplink", actor.user_id, ORG, "ok", "system")]

  async def test_rejects_a_response_without_djuplank(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(DEEP_LINK, answer({}))
    assert (await self.refusal(world, actor)).code == "OBR_BAD_RESPONSE"

  async def test_a_503_carries_its_status(self, world: World, actor: SkvAuditActor) -> None:
    # The deep link route reads it as the service being down.
    world.skv.on(DEEP_LINK, answer({"message": "Service Unavailable"}, 503))
    refused = await self.refusal(world, actor)
    assert (refused.code, refused.status) == ("OBR_HTTP_ERROR", 503)

  @pytest.mark.parametrize(
    "bad",
    [
      "http://sso.skatteverket.se/ombud",
      "https://evil.example/skatteverket.se",
      "https://skatteverket.se.evil.example/",
      "javascript:alert(1)",
      "not a url",
      # A browser reads the backslash as a slash and goes to evil.example.
      "https://evil.example\\.skatteverket.se/",
    ],
  )
  async def test_refuses_a_link_that_is_not_https_on_skatteverket(self, world: World, actor: SkvAuditActor, bad: str) -> None:
    world.skv.on(DEEP_LINK, answer({"djuplank": bad}))
    assert (await self.refusal(world, actor)).code == "OBR_BAD_RESPONSE"

  @pytest.mark.parametrize("good", [LINK, "https://skatteverket.se/ombud", "https://www.test.skatteverket.se/x"])
  async def test_allows_skatteverket_and_its_subdomains(self, good: str) -> None:
    assert is_allowed_deep_link_url(good)


def grant(roll: str, signed: str, until: str | None = None, huvudman: str = ORG) -> Behorighetspost:
  return Behorighetspost(huvudman, roll, signed, until)


def claim(lasombud: str | None = None, moms_ombud: str | None = None, *, opt_in: str = "2026-11-09") -> OmbudGrantClaim:
  return OmbudGrantClaim(opt_in, {"lasombud": lasombud, "moms_ombud": moms_ombud})


def standing(summary: HuvudmanGrantSummary) -> tuple[bool, bool, bool]:
  return summary.active("lasombud"), summary.active("moms_ombud"), summary.recognized


class TestPureHelpers:
  @pytest.mark.parametrize(
    ("signed", "until", "active"),
    [
      ("2026-09-01", None, True),
      ("2026-09-02", None, False),
      ("2026-01-01", "2026-08-31", False),
      ("2026-01-01", "2026-09-01", True),
      ("2026-01-01", "", True),
      ("2026-01-01", None, True),
    ],
  )
  def test_is_grant_active_reads_both_days_as_dates(self, signed: str, until: str | None, active: bool) -> None:
    assert is_grant_active(grant("skol", signed, until), "2026-09-01") is active

  def test_normalize_huvudman_reduces_12_or_13_characters_to_12_digits(self) -> None:
    assert normalize_huvudman(ORG) == ORG
    assert normalize_huvudman("16556000-0000") == ORG
    assert normalize_huvudman("5560000000") is None
    assert normalize_huvudman("someone@example.com") is None

  def test_summarize_grants_lets_only_active_known_roles_decide(self) -> None:
    summary = summarize_grants(
      [
        grant("skol", "2026-01-01"),
        grant("momsdeklaration_ombud", "2026-12-01", huvudman="16556000-0000"),
        grant("DEKL", "2026-01-01"),
        grant("momsdeklaration_ombud", "2026-01-01", huvudman="195001011234"),
        grant("skol", "2026-01-01", huvudman="bad"),
      ],
      "2026-09-01",
    )
    assert set(summary) == {ORG, "195001011234"}
    # The future-dated moms post is not active, so it sets no signing day.
    assert summary[ORG] == HuvudmanGrantSummary(ORG, ["skol", "momsdeklaration_ombud", "DEKL"], True, {"lasombud": "2026-01-01", "moms_ombud": None})
    assert standing(summary[ORG]) == (True, False, True)
    assert standing(summary["195001011234"]) == (False, True, True)

    # Only unknown roles: not recognized even though roles were listed.
    unknown = summarize_grants([grant("ZZ", "2026-01-01")], "2026-09-01")[ORG]
    assert (unknown.roles, standing(unknown)) == (["ZZ"], (False, False, False))

  def test_without_proof_only_a_grant_signed_on_or_after_the_opt_in_counts(self) -> None:
    posts = [grant("skol", "2026-03-01"), grant("skol", "2026-06-15T00:00:00"), grant("momsdeklaration_ombud", "2026-02-01")]
    summary = summarize_grants(posts, "2026-09-01")[ORG]
    # The newest active post decides, compared on its date part.
    assert summary.signed_from == {"lasombud": "2026-06-15", "moms_ombud": "2026-02-01"}
    assert grant_counts_for(summary, "lasombud", claim(opt_in="2026-06-15"))
    assert not grant_counts_for(summary, "lasombud", claim(opt_in="2026-06-16"))
    assert grant_predates_opt_in(summary, "lasombud", claim(opt_in="2026-06-16"))
    assert not grant_counts_for(summary, "moms_ombud", claim(opt_in="2026-05-01"))
    assert grant_predates_opt_in(summary, "moms_ombud", claim(opt_in="2026-05-01"))
    # Nothing granted is neither counted nor "predating".
    assert not grant_counts_for(None, "lasombud", claim(opt_in="2026-01-01"))
    assert not grant_predates_opt_in(None, "lasombud", claim(opt_in="2026-01-01"))

  def test_an_earlier_grant_counts_with_proof_of_that_behorighet_around_the_opt_in(self) -> None:
    """crm#1762."""
    summary = summarize_grants([grant("skol", "2026-07-19"), grant("momsdeklaration_ombud", "2026-07-19")], "2026-11-13")[ORG]
    assert grant_counts_for(summary, "lasombud", claim("2026-11-09"))
    assert not grant_predates_opt_in(summary, "lasombud", claim("2026-11-09"))
    # Each behörighet needs its own proof: a skattekonto read proves nothing about VAT.
    assert not grant_counts_for(summary, "moms_ombud", claim("2026-11-09"))
    assert grant_predates_opt_in(summary, "moms_ombud", claim("2026-11-09"))
    assert grant_counts_for(summary, "moms_ombud", claim(None, "2026-11-09"))
    # Proof older than the grant says nothing about who signed it.
    assert not grant_counts_for(summary, "lasombud", claim("2026-07-18", opt_in="2026-08-01"))
    assert grant_counts_for(summary, "lasombud", claim("2026-07-19", opt_in="2026-08-01"))
    # Proof more than 30 days before the opt-in speaks for nobody now.
    assert not grant_counts_for(summary, "lasombud", claim("2026-10-09"))
    assert grant_counts_for(summary, "lasombud", claim("2026-10-10"))
    # Proof lifts the signing-day rule, it grants nothing the register lacks.
    assert not grant_counts_for(None, "lasombud", claim("2026-11-09"))


class TestTheRegistersRealRoleCodes:
  """Read from the live test service on 2026-11-03: no role is called "Juridiskt läsombud", and `skol` unlocks the skattekonto reads."""

  def test_classifies_skol_and_momsdeklaration_ombud_and_nothing_else(self) -> None:
    roles = ("skol", "momsdeklaration_ombud", "esol", "sk", "es")
    assert [classify_ombud_role(roll) for roll in roles] == ["lasombud", "moms_ombud", None, None, None]

  def test_an_override_replaces_the_default(self, world: World) -> None:
    world.configure(SKATTEVERKET_OMBUD_ROLL_LASOMBUD="skol_prod")
    assert [classify_ombud_role(roll) for roll in ("skol_prod", "skol", "momsdeklaration_ombud")] == ["lasombud", None, "moms_ombud"]

  def test_summarize_grants_recognizes_both_grants_in_the_live_response(self) -> None:
    summary = summarize_grants(
      [
        grant("momsdeklaration_ombud", "2025-05-09", huvudman="161100000001"),
        grant("es", "2026-01-01", huvudman="162700000002"),
        grant("skol", "2015-01-01", huvudman="162700000002"),
        grant("esol", "2020-01-01", huvudman="165100000003"),
      ],
      "2026-11-03",
    )
    assert standing(summary["162700000002"]) == (True, False, True)
    assert standing(summary["161100000001"]) == (False, True, True)
    assert standing(summary["165100000003"]) == (False, False, False)

  @pytest.mark.asyncio
  async def test_a_deep_link_pre_selects_them_without_asking_roller_first(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(DEEP_LINK, answer({"djuplank": "https://sso.test.skatteverket.se/ombud?x=1"}))
    link = await create_utse_ombud_deep_link(world.session, ORG, actor)
    assert link.roller == {"lasombud": "skol", "moms_ombud": "momsdeklaration_ombud"}
    [call] = world.skv.calls
    assert json.loads(call.body or "") == {"ombudsroller": ["skol", "momsdeklaration_ombud"]}

  @pytest.mark.asyncio
  async def test_every_register_call_names_its_content_type(self, world: World) -> None:
    world.skv.on("", answer([]))
    await get_ombud_role_descriptions(world.session)
    await list_ombud_grants(world.session, "ombud_register")
    assert [(c.method, c.headers["Accept"], c.headers["Content-Type"]) for c in world.skv.calls] == [("GET", "application/json", "application/json")] * 2
