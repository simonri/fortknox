"""Port of src/extensions/general/skatteverket/__tests__/transport-audit.test.ts: the transport writes exactly one
skatteverket_api_audit_log row per outbound call (product decision D4: every call, reads included), and no route writes one on top. The
rows are the real ones; only Skatteverket is faked.

The reset guards read three labels with outcome 'ok': 'declaration/lock', 'declaration/submit' and 'agi/submit'. They are pinned below."""

import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from api.common.errors import get_structured_error
from api.common.logger import create_test_logger
from api.skatteverket import api_client
from api.skatteverket.api_client import (
  SYSTEM_AUTH,
  SkatteverketAuthError,
  SkatteverketUnavailableError,
  SkvAudit,
  SkvAuditTarget,
  SkvAuth,
  SkvUnauditedRegisterCall,
  skv_request_with_auth,
  skv_unreachable,
)
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.core_actions import run_validate_agi_uppgift
from api.skatteverket.ombud_client import OmbudApiError, list_ombud_grants
from api.skatteverket.skattekonto_client import get_saldo, get_transaktioner
from api.tests.skatteverket.agi_run import AgiRun
from api.tests.skatteverket.doors import REDOVISARE, Doors, no_answers
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

PERIOD = "202606"
SCOPE = (REDOVISARE, PERIOD)
MONTH = {"periodType": "monthly", "year": 2026, "period": 6}


def in_turn(world: World, *replies: httpx.Response | Exception) -> None:
  """Skatteverket's answers, consumed in call order; one call more fails the test."""
  left = list(replies)

  def reply(_call: Any) -> httpx.Response:
    assert left, "unexpected extra Skatteverket call"
    if isinstance(following := left.pop(0), Exception):
      raise following
    return following

  world.skv.on("", reply)


async def rows(doors: Doors, *fields: str) -> list[tuple[Any, ...]]:
  """The fields of every audit row, in the order written (rows of one test transaction share their created_at)."""
  result = await doors.session.execute(text("SELECT * FROM skatteverket_api_audit_log WHERE company_id = :c ORDER BY ctid"), {"c": doors.company_id})
  return [tuple(str(row[field]) if field == "user_id" and row[field] else row[field] for field in fields) for row in result.mappings()]


class Probe:
  """The transport called directly for the doors' company."""

  def __init__(self, doors: Doors, records: list[Any]) -> None:
    self.doors = doors
    self.records = records

  @property
  def user(self) -> SkvAuth:
    return SkvAuth("user", self.doors.user_id, self.doors.company_id)

  @property
  def actor(self) -> SkvAuditActor:
    return SkvAuditActor(self.doors.company_id, self.doors.user_id)

  def answers(self, *replies: httpx.Response | Exception) -> None:
    in_turn(self.doors.world, *replies)

  async def send(self, audit: SkvAudit, auth: SkvAuth | None = None, method: str = "GET", body: Any = None) -> httpx.Response:
    return await skv_request_with_auth(self.doors.session, auth or self.user, method, "/x", audit, body)

  async def call(self, method: str = "GET", body: Any = None, *, auth: SkvAuth | None = None, endpoint: str = "probe", **target: Any) -> httpx.Response:
    actor = {"company_id": self.doors.company_id, "user_id": self.doors.user_id}
    return await self.send(SkvAuditTarget(endpoint=endpoint, **(actor | target)), auth, method, body)

  async def rows(self, *fields: str) -> list[tuple[Any, ...]]:
    return await rows(self.doors, *fields)


@pytest.fixture
def probe(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Probe:
  doors.world.system_auth("on")
  doors.world.configure(SKATTEVERKET_DISABLED="", CONNECTOR_KEY="", CONNECT_SKV_CANARY_COMPANIES="")
  records: list[Any] = []
  monkeypatch.setattr(api_client, "log", create_test_logger("skatteverket-api-client", records))
  return Probe(doors, records)


def status_of(body: Any) -> Any:
  return body["status"]


class TestOneRowPerOutboundCall:
  async def test_a_2xx_is_ok_with_its_status_correlation_and_request_size(self, probe: Probe) -> None:
    probe.answers(answer({"ok": True}))
    await probe.call("POST", {"a": 1}, ag_registrerad_id=REDOVISARE, redovisningsperiod=PERIOD)
    fields = ("user_id", "endpoint", "auth_mode", "ag_registered_id", "redovisningsperiod", "outcome", "response_status", "request_size_bytes")
    assert await probe.rows(*fields) == [(probe.doors.user_id, "probe", "user", *SCOPE, "ok", 200, len('{"a":1}'))]
    [(correlation_id,)] = await probe.rows("correlation_id")
    assert re.fullmatch(r"[0-9a-f-]{36}", str(correlation_id))

  async def test_any_other_answer_is_skv_error_with_an_excerpt_and_is_still_returned(self, probe: Probe) -> None:
    probe.answers(answer({"kod": "FEL"}, 400))
    response = await probe.call()
    assert (response.status_code, response.json()) == (400, {"kod": "FEL"})
    assert await probe.rows("outcome", "response_status", "error_message") == [("skv_error", 400, '{"kod":"FEL"}')]

  async def test_an_ok_status_is_ok(self, probe: Probe) -> None:
    probe.answers(answer("", 404))
    await probe.call(ok_statuses=(404,), expect_json=True)
    assert await probe.rows("outcome", "response_status") == [("ok", 404)]

  async def test_reads_skatteverkets_own_status_and_needs_json_for_it(self, probe: Probe) -> None:
    probe.answers(answer({"status": "DONE_SUCCESS"}), answer("not json"))
    await probe.call(skv_status_of=status_of)
    await probe.call(skv_status_of=status_of)
    assert await probe.rows("outcome", "response_status", "skv_status") == [("ok", 200, "DONE_SUCCESS"), ("skv_error", 200, None)]

  async def test_a_2xx_that_is_not_json_is_skv_error_when_the_caller_expects_json(self, probe: Probe) -> None:
    probe.answers(answer(""))
    await probe.call(expect_json=True)
    assert await probe.rows("outcome", "response_status") == [("skv_error", 200)]

  async def test_a_mapped_refusal_is_auth_error_and_raises(self, probe: Probe) -> None:
    probe.answers(answer("", 429))
    with pytest.raises(SkatteverketAuthError) as refused:
      await probe.call()
    assert await probe.rows("outcome", "response_status", "error_message") == [("auth_error", 429, str(refused.value))]

  async def test_a_network_failure_is_internal_error_with_no_status_and_raises(self, probe: Probe) -> None:
    probe.answers(RuntimeError("socket hang up"))
    with pytest.raises(RuntimeError, match="socket hang up"):
      await probe.call()
    assert await probe.rows("outcome", "response_status", "error_message") == [("internal_error", None, "socket hang up")]

  async def test_names_a_fetch_fault_waiting_does_not_cure(self, probe: Probe) -> None:
    platform = TypeError("fetch failed")
    platform.__cause__ = Exception("unexpected redirect")
    probe.answers(platform)
    with pytest.raises(RuntimeError, match=r"\(unexpected redirect\)") as raised:
      await probe.call()
    assert raised.value.__cause__ is platform
    assert not skv_unreachable(raised.value)
    # The agent reads a fault, not a retryable "fetch failed".
    assert get_structured_error(raised.value).retryable is False
    assert await probe.rows("outcome", "error_message") == [("internal_error", str(raised.value))]
    assert [(r["endpoint"], r["cause"]) for r in probe.records if r["level"] == "error"] == [("probe", "unexpected redirect")]

  @pytest.mark.parametrize("platform", no_answers())
  async def test_no_answer_is_one_unavailable_error_and_the_row_keeps_the_platforms_words(self, probe: Probe, platform: Exception) -> None:
    probe.answers(platform)
    with pytest.raises(SkatteverketUnavailableError) as raised:
      await probe.call()
    assert raised.value.__cause__ is platform
    assert skv_unreachable(raised.value)
    structured = get_structured_error(raised.value)
    assert (structured.code, structured.retryable) == ("SKATTEVERKET_UNAVAILABLE", True)
    assert await probe.rows("outcome", "response_status", "error_message") == [("internal_error", None, str(platform))]
    assert [record for record in probe.records if record["level"] == "error"] == []

  async def test_writes_no_row_when_nothing_left(self, probe: Probe) -> None:
    stranger = SkvAuth("user", "00000000-0000-4000-8000-000000000001", probe.doors.company_id)
    with pytest.raises(SkatteverketAuthError) as refused:
      await probe.call(auth=stranger)
    assert refused.value.code == "NOT_CONNECTED"
    probe.doors.world.configure(SKATTEVERKET_DISABLED="true")
    with pytest.raises(SkatteverketAuthError):
      await probe.call()
    assert probe.doors.skv.calls == []
    assert await probe.rows("endpoint") == []

  async def test_a_system_call_no_user_started_has_no_user(self, probe: Probe) -> None:
    probe.answers(answer({}))
    await probe.call(auth=SYSTEM_AUTH, endpoint="kvittenser", user_id=None)
    assert await probe.rows("user_id", "endpoint", "auth_mode", "outcome") == [(None, "kvittenser", "system", "ok")]

  async def test_names_the_system_credentials_even_when_a_person_asked(self, probe: Probe) -> None:
    """The row's user is no proof of whose session ran the call."""
    probe.answers(answer({}))
    await probe.call(auth=SYSTEM_AUTH, endpoint="skattekonto/saldo", ag_registrerad_id=REDOVISARE)
    assert await probe.rows("user_id", "auth_mode", "outcome") == [(probe.doors.user_id, "system", "ok")]

  async def test_logs_a_register_call_of_no_company_instead_of_writing_a_row(self, probe: Probe) -> None:
    probe.answers(answer([]))
    await probe.send(SkvUnauditedRegisterCall("roller"), SYSTEM_AUTH)
    total = await probe.doors.session.execute(text("SELECT count(*) FROM skatteverket_api_audit_log"))
    assert total.scalar_one() == 0
    [record] = [r for r in probe.records if r["msg"] == "ombud register call (no company, not in the audit table)"]
    assert (record["level"], record["operation"], record["outcome"], record["responseStatus"]) == ("info", "roller", "ok", 200)


class TestCallersThatReadJson:
  """A 2xx without JSON is skv_error, never ok."""

  async def test_skattekonto_saldo_and_transaktioner(self, probe: Probe) -> None:
    probe.answers(answer(""), answer("<html></html>"))
    with pytest.raises(ValueError):
      await get_saldo(probe.doors.session, probe.user, REDOVISARE, probe.actor)
    with pytest.raises(ValueError):
      await get_transaktioner(probe.doors.session, probe.user, REDOVISARE, None, probe.actor)
    assert await probe.rows("endpoint", "outcome", "response_status") == [
      ("skattekonto/saldo", "skv_error", 200),
      ("skattekonto/transaktioner", "skv_error", 200),
    ]

  async def test_a_company_scoped_ombudshantering_read(self, probe: Probe) -> None:
    probe.answers(answer(""))
    with pytest.raises(OmbudApiError) as refused:
      await list_ombud_grants(probe.doors.session, probe.actor, huvudman=REDOVISARE)
    assert refused.value.code == "OBR_BAD_RESPONSE"
    assert await probe.rows("endpoint", "outcome", "response_status") == [("ombud/autentisieratOmbud", "skv_error", 200)]


VAT_TARGET = {"redovisare": REDOVISARE, "redovisningsperiod": PERIOD}
AGI_TARGET = {"arbetsgivare": REDOVISARE, "period": PERIOD}
type RunBody = Callable[[AgiRun], dict[str, Any]]


class TestRoutes:
  """Exactly one row per outbound call, with its label."""

  FIELDS = ("user_id", "endpoint", "ag_registered_id", "redovisningsperiod", "outcome", "skv_status")

  @pytest.mark.parametrize(
    ("method", "path", "query", "body", "reply", "endpoint", "skv_status"),
    [
      ("POST", "/declaration/validate", None, lambda _: MONTH, {"kontrollResultat": {"resultat": []}}, "declaration/validate", None),
      ("POST", "/declaration/draft", None, lambda _: MONTH, {"kontrollresultat": None}, "declaration/draft", None),
      ("PUT", "/declaration/lock", VAT_TARGET, None, {"signeringsLank": "https://skv.test/sign"}, "declaration/lock", None),
      (
        "POST",
        "/agi/granskningsunderlag",
        None,
        lambda agi: {"salaryRunId": agi.run_id},
        {"link": "https://skv.test/agi", "tillstand": "LOCKED_FOR_SIGNING"},
        "agi/granskningsunderlag",
        "LOCKED_FOR_SIGNING",
      ),
      ("GET", "/agi/kvittenser", AGI_TARGET, None, {"kvittenser": []}, "kvittenser", None),
      ("POST", "/agi/lasUpp", AGI_TARGET, None, {}, "agi/lasUpp", None),
    ],
    ids=["VAT check", "VAT draft", "VAT lock", "AGI granskningsunderlag", "AGI kvittenser", "AGI lasUpp"],
  )
  async def test_one_row(
    self,
    agi: AgiRun,
    method: str,
    path: str,
    query: dict[str, str] | None,
    body: RunBody | None,
    reply: dict[str, Any],
    endpoint: str,
    skv_status: str | None,
  ) -> None:
    in_turn(agi.doors.world, answer(reply))
    status, _ = await agi.doors.call(method, path, body(agi) if body else None, query)
    assert status < 300
    assert len(agi.doors.skv.calls) == 1
    assert await rows(agi.doors, *self.FIELDS) == [(agi.doors.user_id, endpoint, *SCOPE, "ok", skv_status)]

  async def test_agi_kontrollera_hu(self, doors: Doors) -> None:
    """The v1 and MCP validate path."""
    in_turn(doors.world, answer({"status": "OK", "fel": []}))
    payload = {"agRegistreradId": REDOVISARE, "redovisningsPeriod": PERIOD, "summaSkatteavdr": 8200}
    assert (await run_validate_agi_uppgift(doors.context(), "huvuduppgift", payload))["ok"] is True
    assert await rows(doors, *self.FIELDS) == [(doors.user_id, "agi.kontrollera.hu", *SCOPE, "ok", "OK")]

  async def test_the_one_click_vat_submit_is_three_calls_none_labelled_declaration_submit(self, doors: Doors) -> None:
    """Filing is the user's BankID signature after the lock, not a call we make: the guard's 'declaration/submit' never matches."""
    checked = {"kontrollResultat": {"resultat": []}}
    in_turn(doors.world, answer(checked), answer(checked), answer({"signeringsLank": "https://skv.test/sign"}))
    status, _ = await doors.call("POST", "/declaration/submit", MONTH)
    assert status == 200
    assert len(doors.skv.calls) == 3
    assert await rows(doors, "endpoint", "outcome") == [("declaration/validate", "ok"), ("declaration/draft", "ok"), ("declaration/lock", "ok")]

  async def test_a_refused_lock_is_one_skv_error_never_an_ok_guard_row(self, doors: Doors) -> None:
    in_turn(doors.world, answer("already locked", 409))
    status, _ = await doors.call("PUT", "/declaration/lock", None, VAT_TARGET)
    assert status == 409
    assert await rows(doors, "endpoint", "outcome", "response_status") == [("declaration/lock", "skv_error", 409)]

  async def test_the_agi_submit_step_is_the_underlag_and_its_kontroll_both_naming_the_period(self, agi: AgiRun) -> None:
    in_turn(agi.doors.world, answer({"inlamningId": 7}), answer({"status": "DONE_SUCCESS"}))
    status, _ = await agi.doors.call("POST", "/agi/submit", {"salaryRunId": agi.run_id})
    assert status == 200
    assert len(agi.doors.skv.calls) == 2
    assert await rows(agi.doors, *self.FIELDS[1:]) == [
      ("agi/submit", *SCOPE, "ok", None),
      ("agi/kontrollresultat", *SCOPE, "ok", "DONE_SUCCESS"),
    ]

  async def test_the_agi_commit_service_has_a_row_per_call_every_poll_included(self, agi: AgiRun) -> None:
    signing = {"link": "https://skv.test/agi", "tillstand": "LOCKED_FOR_SIGNING"}
    in_turn(agi.doors.world, answer({"inlamningId": 7}), answer({"status": "PROCESSING"}), answer({"status": "DONE_SUCCESS"}), answer(signing))
    assert (await agi.doors.service("commitSubmitAgi", {"salary_run_id": agi.run_id}))["ok"] is True
    assert len(agi.doors.skv.calls) == 4
    assert await rows(agi.doors, "endpoint", "outcome", "skv_status") == [
      ("agi/submit", "ok", None),
      ("agi/kontrollresultat", "ok", "PROCESSING"),
      ("agi/kontrollresultat", "ok", "DONE_SUCCESS"),
      ("agi/granskningsunderlag", "ok", "LOCKED_FOR_SIGNING"),
    ]
