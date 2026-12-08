"""Ports of src/lib/env/__tests__/*-switch.test.ts and signing-seal.test.ts (the `env` argument as in the TS), plus the
settings default the TS read from process.env."""

import inspect

import pytest
from api.common import whatwg_url
from api.common.structured_errors import get_error_entry
from api.common.switches import assistant_chat_switch as chat_switch
from api.common.switches.agent_picture_switch import agent_picture_rollout, is_agent_picture_enabled
from api.common.switches.assistant_chat_switch import (
  assistant_chat_enabled,
  assistant_chat_enabled_for,
  assistant_chat_off_for_everyone,
  assistant_chat_row_shown,
  assistant_chat_until,
)
from api.common.switches.bolaget_switch import (
  bolaget_registers_configured,
  bolaget_registers_rollout,
  bolaget_rollout,
  is_bolaget_enabled,
  is_bolaget_registers_enabled,
)
from api.common.switches.booking_precedent_switch import booking_precedent_rollout, is_booking_precedent_enabled
from api.common.switches.booking_screen_switch import booking_screen_rollout, is_booking_screen_enabled
from api.common.switches.cash_partial_payments_switch import cash_partial_payments_enabled
from api.common.switches.commitments_switch import commitments_enabled_for, commitments_rollout, commitments_rollout_configured
from api.common.switches.company_questions_switch import company_questions_rollout, is_company_questions_enabled
from api.common.switches.loss_carryforward_switch import loss_carryforward_discoverable, loss_carryforward_enabled_for, loss_carryforward_rollout
from api.common.switches.signing_seal import signing_seal_config
from api.common.switches.signing_switch import arsredovisning_signing_enabled_for, signing_enabled_for
from api.common.switches.stock_count_switch import stock_count_configured, stock_count_enabled_for, stock_count_rollout
from api.settings import settings

_CASH_PARTIAL_REFUSAL_SV = "Kontantmetoden kan inte bokföra delbetalningar av en obokförd faktura automatiskt: hela fakturan bokförs vid betalning. Ta emot hela beloppet i en betalning, byt till faktureringsmetoden eller bokför betalningen manuellt som verifikation."  # noqa: E501
A = "AAAAAAAA-0000-4000-8000-000000000001"
B = "BBBBBBBB-0000-4000-8000-000000000002"


class TestAgentPictureSwitch:
  def test_is_off_for_everybody_while_unset_or_blank(self) -> None:
    assert agent_picture_rollout({}) == []
    assert is_agent_picture_enabled(A, {}) is False
    assert is_agent_picture_enabled(A, {"AGENT_PICTURE_COMPANY_IDS": "  "}) is False

  def test_opens_for_the_listed_companies_only_whatever_the_case(self) -> None:
    env = {"AGENT_PICTURE_COMPANY_IDS": f"{A.lower()}, other , other"}
    assert agent_picture_rollout(env) == [A.lower(), "other"]
    assert is_agent_picture_enabled(A, env) is True
    assert is_agent_picture_enabled("third", env) is False
    assert is_agent_picture_enabled(None, env) is False

  def test_opens_for_everyone_with_star(self) -> None:
    assert agent_picture_rollout({"AGENT_PICTURE_COMPANY_IDS": "*"}) == "all"
    assert is_agent_picture_enabled(A, {"AGENT_PICTURE_COMPANY_IDS": "*"}) is True
    assert is_agent_picture_enabled("", {"AGENT_PICTURE_COMPANY_IDS": "*"}) is False


class TestAssistantChatSwitch:
  def test_is_on_while_unset_or_empty(self) -> None:
    assert assistant_chat_enabled({}) is True
    assert assistant_chat_enabled({"ASSISTANT_CHAT_ENABLED": None}) is True
    assert assistant_chat_enabled({"ASSISTANT_CHAT_ENABLED": ""}) is True
    assert assistant_chat_enabled({"ASSISTANT_CHAT_ENABLED": "   "}) is True

  @pytest.mark.parametrize("value", ["true", "1", "on", "yes", "TRUE", "*", "enabled", "nej", "disabled"])
  def test_stays_on_for_anything_but_an_explicit_off_value(self, value: str) -> None:
    assert assistant_chat_enabled({"ASSISTANT_CHAT_ENABLED": value}) is True

  @pytest.mark.parametrize("value", ["false", "0", "off", "no", "FALSE", "Off", " no ", " 0\n"])
  def test_is_off_for(self, value: str) -> None:
    assert assistant_chat_enabled({"ASSISTANT_CHAT_ENABLED": value}) is False


class TestAssistantChatKeptCompanies:
  OFF = {"ASSISTANT_CHAT_ENABLED": "false"}
  KEPT = "aaaaaaaa-0000-4000-8000-000000000001"
  OTHER = "bbbbbbbb-0000-4000-8000-000000000002"
  TODAY = "2026-11-19"

  def test_is_every_company_while_the_chat_is_switched_on(self) -> None:
    assert assistant_chat_enabled_for(self.OTHER, self.TODAY, {}) is True
    assert assistant_chat_enabled_for(None, self.TODAY, {"ASSISTANT_CHAT_COMPANY_IDS": self.KEPT}) is True
    assert assistant_chat_off_for_everyone(self.TODAY, {"ASSISTANT_CHAT_COMPANY_IDS": self.KEPT}) is False

  def test_is_nobody_once_switched_off_with_no_list(self) -> None:
    assert assistant_chat_enabled_for(self.KEPT, self.TODAY, self.OFF) is False
    assert assistant_chat_enabled_for(self.KEPT, self.TODAY, {**self.OFF, "ASSISTANT_CHAT_COMPANY_IDS": " , "}) is False
    assert assistant_chat_off_for_everyone(self.TODAY, self.OFF) is True

  def test_is_the_listed_companies_and_no_other(self) -> None:
    env = {**self.OFF, "ASSISTANT_CHAT_COMPANY_IDS": f" {self.KEPT.upper()} , cccccccc-0000-4000-8000-000000000003"}
    assert assistant_chat_enabled_for(self.KEPT, self.TODAY, env) is True
    assert assistant_chat_enabled_for(self.OTHER, self.TODAY, env) is False
    assert assistant_chat_enabled_for(None, self.TODAY, env) is False
    assert assistant_chat_off_for_everyone(self.TODAY, env) is False

  def test_takes_no_wildcard(self) -> None:
    assert assistant_chat_enabled_for(self.KEPT, self.TODAY, {**self.OFF, "ASSISTANT_CHAT_COMPANY_IDS": "*"}) is False

  def test_ends_for_the_listed_companies_the_day_after_until(self) -> None:
    env = {**self.OFF, "ASSISTANT_CHAT_COMPANY_IDS": self.KEPT, "ASSISTANT_CHAT_UNTIL": "2027-01-31"}
    assert assistant_chat_enabled_for(self.KEPT, "2027-01-30", env) is True
    assert assistant_chat_enabled_for(self.KEPT, "2027-01-31", env) is True
    assert assistant_chat_enabled_for(self.KEPT, "2027-02-01", env) is False
    assert assistant_chat_off_for_everyone("2027-01-31", env) is False
    assert assistant_chat_off_for_everyone("2027-02-01", env) is True

  def test_never_ends_the_chat_for_an_installation_that_has_it_on(self) -> None:
    assert assistant_chat_enabled_for(self.OTHER, "2030-01-01", {"ASSISTANT_CHAT_UNTIL": "2027-01-31"}) is True


class TestAssistantChatRow:
  OFF = {"ASSISTANT_CHAT_ENABLED": "false"}

  def test_is_there_while_the_chat_is_on(self) -> None:
    assert assistant_chat_row_shown("2026-11-19", {}) is True

  def test_stays_for_every_company_while_some_company_has_the_chat(self) -> None:
    env = {**self.OFF, "ASSISTANT_CHAT_COMPANY_IDS": "company-1", "ASSISTANT_CHAT_UNTIL": "2026-12-31"}
    assert assistant_chat_row_shown("2026-11-19", env) is True
    assert assistant_chat_row_shown("2026-12-31", env) is True
    assert assistant_chat_enabled_for("company-2", "2026-11-19", env) is False

  def test_goes_when_the_chat_is_gone_for_everyone(self) -> None:
    env = {**self.OFF, "ASSISTANT_CHAT_COMPANY_IDS": "company-1", "ASSISTANT_CHAT_UNTIL": "2026-12-31"}
    assert assistant_chat_row_shown("2027-01-01", env) is False
    assert assistant_chat_row_shown("2026-11-19", self.OFF) is False


class TestAssistantChatUntil:
  def test_is_a_calendar_day_or_nothing(self) -> None:
    assert assistant_chat_until({"ASSISTANT_CHAT_UNTIL": " 2027-01-31 "}) == "2027-01-31"
    for value in [None, "", "31 januari", "2027-1-31", "2027-02-30", "2027-13-01", "2027-01-31T00:00:00Z"]:
      assert assistant_chat_until({"ASSISTANT_CHAT_UNTIL": value}) is None

  def test_leaves_the_listed_companies_their_chat_when_the_day_is_not_a_date(self) -> None:
    env = {"ASSISTANT_CHAT_ENABLED": "false", "ASSISTANT_CHAT_COMPANY_IDS": "company-1", "ASSISTANT_CHAT_UNTIL": "soon"}
    assert assistant_chat_enabled_for("company-1", "2999-12-31", env) is True


class TestAssistantChatNoIntent:
  def test_has_no_exemption_nothing_the_module_exports_takes_an_intent(self) -> None:
    public = {
      name: value
      for name, value in vars(chat_switch).items()
      if callable(value) and not name.startswith("_") and getattr(value, "__module__", None) == chat_switch.__name__
    }
    assert sorted(public) == [
      "assistant_chat_enabled",
      "assistant_chat_enabled_for",
      "assistant_chat_off_for_everyone",
      "assistant_chat_row_shown",
      "assistant_chat_until",
    ]
    assert sorted(chat_switch.__all__) == sorted(public)
    for fn in public.values():
      assert "intent" not in inspect.signature(fn).parameters


class TestBolagetSwitches:
  def test_are_off_for_everybody_while_unset_or_blank(self) -> None:
    assert bolaget_rollout({}) == []
    assert bolaget_registers_rollout({"BOLAGET_REGISTERS_COMPANY_IDS": "  "}) == []
    assert is_bolaget_enabled(A, {}) is False
    assert is_bolaget_registers_enabled(A, {}) is False
    assert bolaget_registers_configured({}) is False

  def test_opens_the_registers_alone_for_the_listed_companies(self) -> None:
    env = {"BOLAGET_REGISTERS_COMPANY_IDS": f"{A.lower()}, other"}
    assert is_bolaget_registers_enabled(A, env) is True
    assert is_bolaget_registers_enabled(B, env) is False
    assert is_bolaget_registers_enabled(None, env) is False
    assert is_bolaget_enabled(A, env) is False
    assert bolaget_registers_configured(env) is True

  def test_opens_the_registers_for_everyone_with_star_and_nothing_else(self) -> None:
    env = {"BOLAGET_REGISTERS_COMPANY_IDS": "*"}
    assert bolaget_registers_rollout(env) == "all"
    assert is_bolaget_registers_enabled(B, env) is True
    assert is_bolaget_enabled(B, env) is False

  def test_gives_a_company_in_the_whole_rollout_the_registers_too(self) -> None:
    env = {"BOLAGET_COMPANY_IDS": A, "BOLAGET_REGISTERS_COMPANY_IDS": B}
    assert is_bolaget_registers_enabled(A, env) is True
    assert is_bolaget_enabled(A, env) is True
    assert is_bolaget_registers_enabled(B, env) is True
    assert is_bolaget_enabled(B, env) is False
    assert bolaget_registers_configured({"BOLAGET_COMPANY_IDS": A}) is True


class TestBookingPrecedentSwitch:
  def test_is_off_for_everybody_while_unset_or_blank(self) -> None:
    assert booking_precedent_rollout({}) == []
    assert is_booking_precedent_enabled(A, {}) is False
    assert is_booking_precedent_enabled(A, {"BOOKING_PRECEDENT_COMPANY_IDS": "  "}) is False

  def test_opens_for_the_listed_companies_only_whatever_the_case(self) -> None:
    env = {"BOOKING_PRECEDENT_COMPANY_IDS": f"{A.lower()}, other , other"}
    assert booking_precedent_rollout(env) == [A.lower(), "other"]
    assert is_booking_precedent_enabled(A, env) is True
    assert is_booking_precedent_enabled("third", env) is False
    assert is_booking_precedent_enabled(None, env) is False

  def test_opens_for_everyone_with_star(self) -> None:
    assert booking_precedent_rollout({"BOOKING_PRECEDENT_COMPANY_IDS": "*"}) == "all"
    assert is_booking_precedent_enabled(A, {"BOOKING_PRECEDENT_COMPANY_IDS": "*"}) is True
    assert is_booking_precedent_enabled("", {"BOOKING_PRECEDENT_COMPANY_IDS": "*"}) is False


class TestBookingScreenSwitch:
  A = "11111111-1111-4111-8111-111111111111"
  B = "22222222-2222-4222-8222-222222222222"

  def test_rollout_is_nobody_when_unset_or_blank(self) -> None:
    assert booking_screen_rollout({}) == []
    assert booking_screen_rollout({"BOOKING_SCREEN_COMPANY_IDS": "   "}) == []

  def test_rollout_is_everyone_for_a_star(self) -> None:
    assert booking_screen_rollout({"BOOKING_SCREEN_COMPANY_IDS": " * "}) == "all"

  def test_rollout_lists_each_id_once_trimmed_and_lowercased(self) -> None:
    assert booking_screen_rollout({"BOOKING_SCREEN_COMPANY_IDS": f" {self.A.upper()}, {self.B},,{self.A} "}) == [self.A, self.B]

  def test_is_off_without_a_company(self) -> None:
    assert is_booking_screen_enabled(None, {"BOOKING_SCREEN_COMPANY_IDS": "*"}) is False

  def test_is_off_for_everyone_while_unset(self) -> None:
    assert is_booking_screen_enabled(self.A, {}) is False

  def test_is_on_for_a_listed_company_whatever_the_case(self) -> None:
    env = {"BOOKING_SCREEN_COMPANY_IDS": self.A}
    assert is_booking_screen_enabled(self.A, env) is True
    assert is_booking_screen_enabled(self.A.upper(), env) is True
    assert is_booking_screen_enabled(self.B, env) is False

  def test_is_on_for_every_company_with_a_star(self) -> None:
    assert is_booking_screen_enabled(self.B, {"BOOKING_SCREEN_COMPANY_IDS": "*"}) is True


class TestCashPartialPaymentsSwitch:
  def test_is_off_unless_it_says_1_or_true(self) -> None:
    assert cash_partial_payments_enabled({}) is False
    assert cash_partial_payments_enabled({"CASH_PARTIAL_PAYMENTS_ENABLED": ""}) is False
    assert cash_partial_payments_enabled({"CASH_PARTIAL_PAYMENTS_ENABLED": "0"}) is False
    assert cash_partial_payments_enabled({"CASH_PARTIAL_PAYMENTS_ENABLED": "yes"}) is False
    assert cash_partial_payments_enabled({"CASH_PARTIAL_PAYMENTS_ENABLED": "1"}) is True
    assert cash_partial_payments_enabled({"CASH_PARTIAL_PAYMENTS_ENABLED": " TRUE "}) is True

  def test_leaves_the_refusal_in_the_words_it_always_had(self) -> None:
    entry = get_error_entry("INVOICE_PAID_CASH_PARTIAL_UNSUPPORTED")
    assert entry is not None
    assert entry.message_sv == _CASH_PARTIAL_REFUSAL_SV


class TestCommitmentsSwitch:
  def test_is_off_for_everybody_while_unset_or_blank(self) -> None:
    assert commitments_rollout({}) == []
    assert commitments_enabled_for(A, {"BOLAGET_COMPANY_IDS": "  "}) is False
    assert commitments_rollout_configured({}) is False

  def test_opens_for_the_listed_companies_only_whatever_the_case(self) -> None:
    env = {"BOLAGET_COMPANY_IDS": f"{A.lower()}, other"}
    assert commitments_enabled_for(A, env) is True
    assert commitments_enabled_for("third", env) is False
    assert commitments_enabled_for(None, env) is False
    assert commitments_rollout_configured(env) is True

  def test_opens_for_everyone_with_star(self) -> None:
    assert commitments_enabled_for(A, {"BOLAGET_COMPANY_IDS": "*"}) is True
    assert commitments_rollout({"BOLAGET_COMPANY_IDS": "*"}) == "all"


class TestCompanyQuestionsSwitch:
  def test_is_off_for_everybody_while_unset_or_blank(self) -> None:
    assert company_questions_rollout({}) == []
    assert is_company_questions_enabled(A, {}) is False
    assert is_company_questions_enabled(A, {"COMPANY_QUESTIONS_COMPANY_IDS": "  "}) is False

  def test_opens_for_the_listed_companies_only_whatever_the_case(self) -> None:
    env = {"COMPANY_QUESTIONS_COMPANY_IDS": f"{A.lower()}, other , other"}
    assert company_questions_rollout(env) == [A.lower(), "other"]
    assert is_company_questions_enabled(A, env) is True
    assert is_company_questions_enabled("third", env) is False
    assert is_company_questions_enabled(None, env) is False

  def test_opens_for_everyone_with_star(self) -> None:
    assert company_questions_rollout({"COMPANY_QUESTIONS_COMPANY_IDS": "*"}) == "all"
    assert is_company_questions_enabled(A, {"COMPANY_QUESTIONS_COMPANY_IDS": "*"}) is True
    assert is_company_questions_enabled("", {"COMPANY_QUESTIONS_COMPANY_IDS": "*"}) is False


class TestLossCarryforwardSwitch:
  LA = "0b6a3c9e-1111-4c1a-9f00-000000000001"
  LB = "0b6a3c9e-2222-4c1a-9f00-000000000002"

  def test_is_off_for_everyone_while_unset_or_empty(self) -> None:
    assert loss_carryforward_rollout({}) == []
    assert loss_carryforward_enabled_for(self.LA, {}) is False
    assert loss_carryforward_enabled_for(self.LA, {"BOLAGET_COMPANY_IDS": "  "}) is False
    assert loss_carryforward_discoverable({}) is False

  def test_opens_every_company_for_star_1_or_true(self) -> None:
    for value in ["*", "1", "true", " TRUE "]:
      assert loss_carryforward_rollout({"BOLAGET_COMPANY_IDS": value}) == "all"
      assert loss_carryforward_enabled_for(self.LA, {"BOLAGET_COMPANY_IDS": value}) is True
      assert loss_carryforward_discoverable({"BOLAGET_COMPANY_IDS": value}) is True

  def test_opens_only_the_listed_companies(self) -> None:
    env = {"BOLAGET_COMPANY_IDS": f" {self.LA.upper()} ,, "}
    assert loss_carryforward_enabled_for(self.LA, env) is True
    assert loss_carryforward_enabled_for(self.LB, env) is False
    assert loss_carryforward_enabled_for(None, env) is False
    assert loss_carryforward_discoverable(env) is True


class TestSigningSeal:
  ALL = {
    "SIGNING_SEAL_P12_BASE64": "TUlJ\nS0Z3\n",
    "SIGNING_SEAL_P12_PASSWORD": " pass word ",
    "SIGNING_SEAL_TSA_URLS": "http://tsa-1.example, https://tsa-2.example/tsr ,",
  }

  def test_is_off_while_nothing_is_set(self) -> None:
    assert signing_seal_config({}) == {"state": "off"}
    assert signing_seal_config({"SIGNING_SEAL_P12_BASE64": " ", "SIGNING_SEAL_TSA_URLS": ""}) == {"state": "off"}

  def test_is_on_with_all_three(self) -> None:
    assert signing_seal_config(self.ALL) == {
      "state": "on",
      "p12Base64": "TUlJS0Z3",
      "password": " pass word ",
      "timestampUrls": ["http://tsa-1.example/", "https://tsa-2.example/tsr"],
    }

  def test_names_what_is_missing_from_a_half_filled_set(self) -> None:
    assert signing_seal_config({"SIGNING_SEAL_P12_BASE64": "TUlJ"}) == {
      "state": "incomplete",
      "missing": ["SIGNING_SEAL_P12_PASSWORD", "SIGNING_SEAL_TSA_URLS"],
    }
    assert signing_seal_config({**self.ALL, "SIGNING_SEAL_P12_BASE64": None}) == {"state": "incomplete", "missing": ["SIGNING_SEAL_P12_BASE64"]}

  def test_counts_an_authority_only_when_it_is_an_http_address_each_once(self) -> None:
    assert signing_seal_config({**self.ALL, "SIGNING_SEAL_TSA_URLS": "tsa.example, ftp://tsa.example"}) == {
      "state": "incomplete",
      "missing": ["SIGNING_SEAL_TSA_URLS"],
    }
    config = signing_seal_config({**self.ALL, "SIGNING_SEAL_TSA_URLS": "https://tsa.example, not a url, https://tsa.example/"})
    assert config["state"] == "on"
    assert config.get("timestampUrls") == ["https://tsa.example/"]


class TestStockCountSwitch:
  def test_is_off_for_everyone_while_unset(self) -> None:
    assert stock_count_rollout({}) == []
    assert stock_count_configured({}) is False
    assert stock_count_enabled_for("company-1", {}) is False

  def test_opens_the_listed_companies_case_insensitively_or_everyone_with_star(self) -> None:
    env = {"BOLAGET_COMPANY_IDS": " Company-1 , company-2,"}
    assert stock_count_enabled_for("company-1", env) is True
    assert stock_count_enabled_for("company-3", env) is False
    assert stock_count_configured(env) is True
    assert stock_count_enabled_for("anyone", {"BOLAGET_COMPANY_IDS": "*"}) is True
    assert stock_count_enabled_for(None, {"BOLAGET_COMPANY_IDS": "*"}) is False


# `new URL(value).href`, recorded from Node 24 (the signing seal dedupes its authorities on it).
_NODE_HREFS = [
  ("http://tsa-1.example", "http://tsa-1.example/"),
  ("https://tsa-2.example/tsr", "https://tsa-2.example/tsr"),
  ("HTTPS://User:Pa ss@Tsa.Example:443/a/../b?x=1 2#frag ment`", "https://User:Pa%20ss@tsa.example/b?x=1%202#frag%20ment%60"),
  ("http://u@h:8080", "http://u@h:8080/"),
  ("http://:@h/", "http://h/"),
  ("http://a@b@c/p", "http://a%40b@c/p"),
  ("https://blåbär.se/x?ä#ö", "https://xn--blbr-noae.se/x?%C3%A4#%C3%B6"),
  ("http://h/%7e?q#", "http://h/%7e?q#"),
  ("https://h\\a\\b", "https://h/a/b"),
  ("ws://h:80/x", "ws://h/x"),
  ("ftp://u:p:q@h:21/", "ftp://u:p%3Aq@h/"),
  ("http://u:p#x@h/", None),
  (" http://h/\tx ", "http://h/x"),
]


class TestUrlHref:
  @pytest.mark.parametrize(("value", "href"), _NODE_HREFS)
  def test_matches_new_url_href(self, value: str, href: str | None) -> None:
    assert whatwg_url.url_href(value) == href


class TestSwitchesReadSettings:
  def test_read_the_fortknox_settings_when_no_env_is_given(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", f" {A} ")
    monkeypatch.setattr(settings, "SIGNING_ENABLED", "1")
    monkeypatch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "off")
    assert is_bolaget_enabled(A) is True
    assert stock_count_enabled_for(B) is False
    assert signing_enabled_for(B) is True
    assert arsredovisning_signing_enabled_for(B) is False
    assert assistant_chat_enabled() is False
