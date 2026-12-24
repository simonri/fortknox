"""Port of src/lib/bank-sync/__tests__/sync-hold-message.test.ts (8): what a person reads when a bank sync is held back
(api.transactions.sync_hold_message). The web copy's suite is apps/web/src/lib/bank-sync/sync-hold-message.test.ts."""

import re
from datetime import datetime
from typing import Any

from api.common.structured_errors import get_error_entry
from api.transactions.sync_hold_message import SYNC_HOLD_UNTIMED, rate_limit_messages, sync_cooldown_messages, sync_hold_message


def _ms(iso: str) -> float:
  return datetime.fromisoformat(iso).timestamp() * 1000


NOW = _ms("2026-11-11T14:29:19Z")  # 15:29 in Stockholm
IN_14_MIN = "2026-11-11T14:43:00.000Z"  # 15:43 in Stockholm


class TestSyncCooldownMessages:
  def test_names_the_stockholm_clock_time_as_at_the_earliest_and_claims_nothing_about_the_rows(self) -> None:
    messages = sync_cooldown_messages(_ms(IN_14_MIN), NOW)
    assert messages["sv"] == "En synkning startades nyligen. Du kan synka igen tidigast 15:43."
    assert messages["en"] == "A sync was started recently. You can sync again at 15:43 (Swedish time) at the earliest."
    # The code also answers while a sync runs and after one that failed: never "fresh".
    assert not re.search(r"färsk|fresh", messages["sv"] + messages["en"], re.IGNORECASE)

  def test_rounds_a_hold_that_ends_inside_a_minute_up_to_the_next_one_across_the_hour_and_the_day(self) -> None:
    # 15:43:45: at 15:43:10 the hold still stands, so the earliest minute is 15:44.
    assert "tidigast 15:44." in sync_cooldown_messages(_ms("2026-11-11T14:43:45Z"), NOW)["sv"]
    assert "tidigast 16:00." in sync_cooldown_messages(_ms("2026-11-11T14:59:00.001Z"), NOW)["sv"]
    assert "tidigast 12 nov. 00:00." in sync_cooldown_messages(_ms("2026-11-11T22:59:30Z"), NOW)["sv"]


class TestSyncHoldMessage:
  # The toast a person got on Synka nu inside the cooldown read "Vänta tills next_allowed_at innan du synkar igen" (22
  # times, 2026-10-29 to 2026-11-11): the registry sentence, written for agents, shown as is.
  def test_words_a_cooldown_envelope_with_the_time_in_the_readers_language(self) -> None:
    details = {"connection_id": "c-1", "next_allowed_at": IN_14_MIN, "retry_after_seconds": 821}
    assert sync_hold_message("BANK_SYNC_COOLDOWN", details, "sv", NOW) == "En synkning startades nyligen. Du kan synka igen tidigast 15:43."
    assert (
      sync_hold_message("BANK_SYNC_COOLDOWN", details, "en", NOW) == "A sync was started recently. You can sync again at 15:43 (Swedish time) at the earliest."
    )

  def test_words_the_banks_read_limit_with_the_same_sentence_the_enable_banking_door_answers(self) -> None:
    until = "2026-11-12T07:00:00.000Z"  # another Stockholm day: the day comes first
    assert sync_hold_message("BANK_RATE_LIMITED", {"next_allowed_at": until, "status": "active"}, "sv", NOW) == rate_limit_messages(_ms(until), NOW)["sv"]
    assert "Försök igen tidigast 12 nov. 08:00." in (sync_hold_message("BANK_RATE_LIMITED", {"next_allowed_at": until}, "sv", NOW) or "")

  def test_the_banks_short_throttle_is_over_in_a_minute_never_a_clock_time_and_the_persons_english(self) -> None:
    assert sync_hold_message("BANK_THROTTLED", {"next_allowed_at": IN_14_MIN}, "sv", NOW) == "Banken är upptagen just nu. Försök igen om en stund."
    assert sync_hold_message("BANK_THROTTLED", {"next_allowed_at": IN_14_MIN}, "en", NOW) == "The bank is busy right now. Try again in a moment."

  def test_never_hands_a_person_a_field_name_every_hold_both_languages_with_a_time_without_one_with_one_that_is_not_one(self) -> None:
    details: Any
    for code in SYNC_HOLD_UNTIMED:
      for details in ({"next_allowed_at": IN_14_MIN}, {}, None, {"next_allowed_at": "soon"}, {"next_allowed_at": 1794408180000}):
        for locale in ("sv", "en"):
          words = sync_hold_message(code, details, locale, NOW)
          assert isinstance(words, str), f"{code} {locale} {details}"
          assert not re.search(r"\b[a-z]+(?:_[a-z0-9]+)+\b", words), f"{code} {locale} {details}"

  def test_without_a_time_the_swedish_sentence_is_the_registrys_own_word_for_word(self) -> None:
    for code, words in SYNC_HOLD_UNTIMED.items():
      entry = get_error_entry(code)
      assert entry is not None and entry.message_sv == words["sv"], code
      assert sync_hold_message(code, {}, "sv", NOW) == words["sv"], code

  def test_answers_none_for_every_other_code_a_key_of_object_included(self) -> None:
    assert sync_hold_message("BANK_SYNC_FAILED", {"next_allowed_at": IN_14_MIN}, "sv", NOW) is None
    assert sync_hold_message("constructor", {"next_allowed_at": IN_14_MIN}, "sv", NOW) is None
    assert sync_hold_message("toString", {}, "en", NOW) is None
    assert sync_hold_message(None, {"next_allowed_at": IN_14_MIN}, "sv", NOW) is None
