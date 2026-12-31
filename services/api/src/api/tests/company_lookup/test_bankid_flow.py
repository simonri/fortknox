"""The signed flow cookie and the identification sealed in it (port of src/extensions/general/tic/__tests__/bankid-flow-cookie.test.ts and
bankid-flow-result.test.ts)."""

import base64
import json
from dataclasses import replace
from typing import Any
from urllib.parse import quote

import pytest
from api.auth.session_timeout import now_ms
from api.company_lookup.tic import bankid_flow_cookie
from api.company_lookup.tic.bankid_flow_cookie import (
  BANKID_FLOW_COOKIE,
  FLOW_VERIFIED_WINDOW_SECONDS,
  FLOW_WINDOW_SECONDS,
  MAX_TOTAL_LIFE_SECONDS,
  BankIdFlowResult,
  BankIdFlowState,
  clear_bankid_flow_cookies,
  is_bankid_flow_mode,
  read_bankid_flow,
  set_bankid_flow_cookies,
  sign_bankid_flow,
  verify_bankid_flow,
)
from api.company_lookup.tic.bankid_flow_result import open_bankid_result, seal_bankid_result
from api.company_lookup.tic.bankid_types import BankIdUser
from api.settings import settings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

T0 = 1_700_000_000_000
STATE = BankIdFlowState(session_id="sess-1", flow_id="flow-1", mode="signup", started_at=T0, expires_at=T0 + FLOW_WINDOW_SECONDS * 1000)
USER: BankIdUser = {"personalNumber": "199001011234", "givenName": "Anna", "surname": "Andersson", "name": "Anna Andersson"}


@pytest.fixture(autouse=True)
def key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)


def verified(state: BankIdFlowState, now: int = T0) -> BankIdFlowState | None:
  return verify_bankid_flow(sign_bankid_flow(state), now=now)


def payload_of(wire: Any) -> str:
  return base64.urlsafe_b64encode(json.dumps(wire).encode()).rstrip(b"=").decode()


def signed_wire(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> str:
  """A cookie this server signed over a payload it would never write."""
  wire = {**bankid_flow_cookie._to_wire(STATE), **overrides}
  with monkeypatch.context() as patch:
    patch.setattr(bankid_flow_cookie, "_to_wire", lambda _state: {k: v for k, v in wire.items() if v is not ...})
    return sign_bankid_flow(STATE)


class TestSignAndVerify:
  def test_round_trips_a_flow_and_the_owner_of_a_link(self) -> None:
    link = replace(STATE, mode="link", user_id="user-1")
    assert (verified(STATE, T0 + 1000), verified(link)) == (STATE, link)

  def test_rejects_a_link_flow_without_an_owner(self) -> None:
    """The shape that binds one person's personnummer to the next person at a shared browser."""
    assert verified(replace(STATE, mode="link")) is None

  def test_the_session_id_is_not_in_the_clear(self) -> None:
    signed = sign_bankid_flow(STATE)
    assert "sess-1" not in signed
    assert len(signed.split(".")) == 2

  def test_rejects_a_tampered_payload(self) -> None:
    payload, signature = sign_bankid_flow(STATE).split(".")
    wire = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    forged = payload_of({**wire, "sessionId": "attacker-session"})
    assert verify_bankid_flow(f"{forged}.{signature}", now=T0) is None

  @pytest.mark.parametrize("ending", ["", ".", ".x"])
  def test_rejects_an_unsigned_cookie_a_script_could_plant(self, ending: str) -> None:
    payload = sign_bankid_flow(STATE).split(".")[0]
    assert verify_bankid_flow(payload + ending, now=T0) is None

  def test_rejects_a_cookie_signed_with_another_secret(self) -> None:
    assert verify_bankid_flow(sign_bankid_flow(STATE, {"BANKID_ENCRYPTION_KEY": "b" * 64}), now=T0) is None

  @pytest.mark.parametrize("value", [None, "", "not.a.cookie", "...."])
  def test_rejects_malformed_and_empty_values(self, value: str | None) -> None:
    assert verify_bankid_flow(value, now=T0) is None

  def test_expires_on_the_servers_clock(self) -> None:
    assert verified(STATE, int(STATE.expires_at)) == STATE
    assert verified(STATE, int(STATE.expires_at) + 1) is None

  def test_refuses_an_expiry_further_out_than_the_longest_window(self) -> None:
    assert verified(replace(STATE, expires_at=T0 + 24 * 3600 * 1000)) is None
    longest = replace(STATE, expires_at=T0 + FLOW_VERIFIED_WINDOW_SECONDS * 1000)
    assert verified(longest) == longest

  def test_caps_the_whole_flow_from_its_start(self) -> None:
    """/poll pushes the expiry out when the identification is complete; polling in a loop must not keep it alive for ever."""
    cap = MAX_TOTAL_LIFE_SECONDS * 1000
    late = replace(STATE, expires_at=T0 + cap + 60_000)
    assert verified(late, T0 + cap) == late
    assert verified(late, T0 + cap + 1) is None

  def test_rejects_a_start_in_the_future(self) -> None:
    assert verified(replace(STATE, started_at=T0 + 60_000)) is None

  @pytest.mark.parametrize(
    "overrides", [{"mode": "admin"}, {"flowId": ...}, {"flowId": ""}, {"sessionId": ""}, {"version": 2}, {"version": True}, {"userId": ""}, {"expiresAt": "x"}]
  )
  def test_rejects_a_shape_it_does_not_know(self, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]) -> None:
    assert verify_bankid_flow(signed_wire(monkeypatch), now=T0) == STATE
    assert verify_bankid_flow(signed_wire(monkeypatch, **overrides), now=T0) is None

  def test_carries_a_sealed_identification(self) -> None:
    sealed = replace(STATE, result=BankIdFlowResult(enc="AbC-_123", completed_at=T0 + 5000))
    assert verified(sealed, T0 + 6000) == sealed

  @pytest.mark.parametrize(
    "result",
    [
      {"enc": "", "completedAt": T0},
      {"enc": "not base64url!", "completedAt": T0},
      {"enc": "a" * 2049, "completedAt": T0},
      {"enc": "AbC", "completedAt": "soon"},
      {"enc": "AbC", "completedAt": None},
      "AbC",
      42,
    ],
  )
  def test_rejects_a_seal_this_server_never_makes(self, monkeypatch: pytest.MonkeyPatch, result: Any) -> None:
    assert verify_bankid_flow(signed_wire(monkeypatch, result=result), now=T0) is None

  def test_refuses_to_run_without_a_secret(self) -> None:
    with pytest.raises(ValueError, match="requires BANKID_ENCRYPTION_KEY"):
      sign_bankid_flow(STATE, {})
    assert verify_bankid_flow(sign_bankid_flow(STATE), {}, T0) is None


def test_the_modes_are_exactly_three() -> None:
  assert [is_bankid_flow_mode(m) for m in ("login", "signup", "link")] == [True] * 3
  assert [is_bankid_flow_mode(m) for m in ("unlink", "", None)] == [False] * 3


def live(**overrides: Any) -> str:
  return quote(sign_bankid_flow(replace(STATE, started_at=now_ms(), expires_at=now_ms() + 60_000, **overrides)))


class TestReadBankIdFlow:
  def test_reads_its_own_cookie_among_others(self) -> None:
    flow = read_bankid_flow(Headers({"cookie": f"sb-access-token=abc; {BANKID_FLOW_COOKIE}={live()}; other=1"}))
    assert flow is not None and flow.session_id == "sess-1"

  def test_two_cookies_of_the_name_are_no_flow(self) -> None:
    """A script plants the same name at a longer path, which the browser sends first."""
    planted = live(session_id="attacker-session")
    assert read_bankid_flow(Headers({"cookie": f"{BANKID_FLOW_COOKIE}={planted}; {BANKID_FLOW_COOKIE}={live()}"})) is None

  @pytest.mark.parametrize("cookie", [None, "accounted-bankid-active={live}", BANKID_FLOW_COOKIE + "=%E0%A4%A"])
  def test_answers_none_without_a_readable_cookie(self, cookie: str | None) -> None:
    headers = Headers({} if cookie is None else {"cookie": cookie.replace("{live}", live())})
    assert read_bankid_flow(headers) is None


def flow_cookie(response: Response) -> str:
  (header,) = response.headers.getlist("set-cookie")
  assert header.startswith(f"{BANKID_FLOW_COOKIE}=")
  return header.split(";", 1)[1].lower()


class TestCookieAttributes:
  def issued(self, life_ms: int) -> str:
    response = JSONResponse({})
    set_bankid_flow_cookies(response, replace(STATE, started_at=T0, expires_at=T0 + life_ms), now=T0)
    return flow_cookie(response)

  def attributes(self, header: str) -> set[str]:
    return {part.strip() for part in header.split(";")}

  def test_is_a_host_cookie_that_script_cannot_read(self) -> None:
    assert BANKID_FLOW_COOKIE.startswith("__Host-")
    # Lax, not Strict: the BankID app returns the user from outside the site.
    assert self.attributes(self.issued(120_000)) == {"httponly", "secure", "path=/", "samesite=lax", "max-age=120"}

  def test_an_almost_expired_flow_is_not_a_deletion(self) -> None:
    assert "max-age=1" in self.attributes(self.issued(100))

  def test_clears_with_the_attributes_it_set(self) -> None:
    response = JSONResponse({})
    clear_bankid_flow_cookies(response)
    assert self.attributes(flow_cookie(response)) == {"httponly", "secure", "path=/", "samesite=lax", "max-age=0"}


class TestSealedResult:
  def test_round_trips_through_the_flow(self) -> None:
    result = seal_bankid_result(USER, T0)
    assert result.completed_at == T0
    assert open_bankid_result(replace(STATE, result=result)) == USER

  def test_keeps_only_the_four_fields_the_routes_use(self) -> None:
    noisy: Any = {**USER, "extra": "ignored"}
    assert open_bankid_result(replace(STATE, result=seal_bankid_result(noisy))) == USER

  def test_never_puts_the_personnummer_or_the_name_in_the_clear(self) -> None:
    enc = seal_bankid_result(USER).enc
    decoded = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4))
    assert "199001011234" not in enc
    assert b"199001011234" not in decoded and b"Andersson" not in decoded
    assert "=" not in enc

  def test_a_flow_without_a_seal_means_ask_tic(self) -> None:
    assert open_bankid_result(STATE) is None

  def test_a_tampered_seal_does_not_raise(self) -> None:
    result = seal_bankid_result(USER)
    raw = bytearray(base64.urlsafe_b64decode(result.enc + "=" * (-len(result.enc) % 4)))
    raw[-1] ^= 0xFF
    for enc in (base64.urlsafe_b64encode(raw).rstrip(b"=").decode(), "not-ciphertext"):
      assert open_bankid_result(replace(STATE, result=replace(result, enc=enc))) is None

  def test_a_seal_made_under_another_key_does_not_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
    result = seal_bankid_result(USER)
    monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "b" * 64)
    assert open_bankid_result(replace(STATE, result=result)) is None

  def test_plaintext_that_is_no_bankid_user_does_not_open(self) -> None:
    assert open_bankid_result(replace(STATE, result=seal_bankid_result({**USER, "personalNumber": ""}))) is None
    nameless: Any = {key: value for key, value in USER.items() if key != "name"}
    assert open_bankid_result(replace(STATE, result=seal_bankid_result(nameless))) is None
