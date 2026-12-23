"""Port of src/lib/cash-accounts/__tests__/selection-refusal.test.ts: the sentence a refused bank-picker save answers with."""

import inspect
import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from api.cash_accounts import configuration, psd2
from api.cash_accounts.selection_refusal import (
  bank_account_label,
  iban_last4,
  ledger_synced_elsewhere_message,
  named_selection_refusal,
  parse_selection_refusal_detail,
)
from api.common.structured_errors import has_error_entry

ACCOUNT_ID = "7a0f0c1e-0000-4000-8000-000000000001"
DASHES = re.compile("[\u2013\u2014]")


def detail(overrides: dict[str, Any] | None = None, account: dict[str, Any] | None = None) -> str:
  """The shape cash_account_refusal_detail returns."""
  return json.dumps(
    {
      "ledger_account": "1930",
      "cash_account": {
        "id": ACCOUNT_ID,
        "ledger_account": "1931",
        "name": "Företagskonto",
        "iban_last4": "7466",
        "currency": "SEK",
        "enabled": True,
        "bank_name": "SEB",
        "connection_status": "active",
        "connection_live": True,
        **(account or {}),
      },
      **(overrides or {}),
    }
  )


def parsed(overrides: dict[str, Any] | None = None, account: dict[str, Any] | None = None) -> dict[str, Any]:
  result = parse_selection_refusal_detail(detail(overrides, account))
  assert result is not None
  return result


def refusal(code: str, value: dict[str, Any] | None) -> str:
  sentence = named_selection_refusal(code, value)
  assert sentence is not None
  return sentence


class TestParseSelectionRefusalDetail:
  def test_reads_the_detail_the_database_attaches_to_a_refusal(self) -> None:
    assert parsed({"dependencies": ["reconciliation-attachment"]}) == {
      "ledger_account": "1930",
      "cash_account": {
        "id": ACCOUNT_ID,
        "ledger_account": "1931",
        "name": "Företagskonto",
        "iban_last4": "7466",
        "currency": "SEK",
        "bank_name": "SEB",
        "connection_live": True,
      },
      "dependencies": ["reconciliation-attachment"],
    }

  @pytest.mark.parametrize(
    "raw",
    [
      pytest.param(None, id="no detail"),
      pytest.param("Failing row contains (...)", id="a plain sentence"),
      pytest.param('{"ledger_account":', id="broken JSON"),
      pytest.param(detail({"ledger_account": "2440"}), id="a ledger outside class 19"),
      pytest.param(json.dumps({"ledger_account": "1930"}), id="no cash account"),
      pytest.param(detail({}, {"id": None}), id="a cash account without id"),
    ],
  )
  def test_ignores(self, raw: str | None) -> None:
    assert parse_selection_refusal_detail(raw) is None


class TestBankAccountLabel:
  @pytest.mark.parametrize(
    ("account", "label"),
    [
      ({"name": "Företagskonto", "bank_name": "SEB", "iban_last4": "7466"}, "bankkontot Företagskonto (SEB ••7466)"),
      ({"name": "Företagskonto (SEK)"}, "bankkontot Företagskonto (SEK)"),
      ({"bank_name": "Swedbank", "iban_last4": "1234"}, "bankkontot Swedbank ••1234"),
      ({"name": "  "}, "ett annat bankkonto"),
    ],
  )
  def test_names(self, account: dict[str, Any], label: str) -> None:
    assert bank_account_label(account) == label

  def test_takes_the_iban_tail_after_removing_the_spaces_banks_format_it_with(self) -> None:
    assert iban_last4("SE45 5000 0000 0583 9825 7466") == "7466"
    assert iban_last4(None) is None


class TestNamedSelectionRefusal:
  def test_names_the_account_both_ledgers_and_the_way_out_when_the_moving_account_cannot_be_retired(self) -> None:
    sentence = refusal("CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES", parsed({"dependencies": ["reconciliation-attachment", "invoice-configuration"]}))
    assert sentence == (
      "Bankkontot Företagskonto (SEB ••7466) kan inte flyttas från 1931 till 1930 automatiskt, eftersom kontot på 1931 "
      + "har underlag bifogade till en avstämning och har betalningsuppgifter för fakturor. Inget sparades. "
      + "Behåll 1931, eller kontakta supporten så hjälper vi dig att flytta det."
    )

  def test_tells_a_ledger_another_connection_syncs_the_same_account_onto_apart_from_another_physical_account(self) -> None:
    claimed = refusal("CASH_ACCOUNT_LEDGER_CLAIMED", parsed({}, {"ledger_account": "1930"}))
    assert "Bokföringskonto 1930 används redan av bankkontot Företagskonto (SEB ••7466), som hämtas via en annan bankkoppling." in claimed
    assert "koppla från den andra under Inställningar > Kopplingar > Bank" in claimed

    synced = refusal("CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT", parsed({}, {"ledger_account": "1930"}))
    assert synced == ledger_synced_elsewhere_message([{"ledger": "1930", "label": "bankkontot Företagskonto (SEB ••7466)"}])
    assert "Inställningar > Kopplingar > Bank, tre punkter vid den banken, Välj konton" in synced

    manual = refusal(
      "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT",
      parsed({}, {"ledger_account": "1930", "name": "Sparkonto", "bank_name": None, "connection_live": False}),
    )
    assert "Bokföringskonto 1930 tillhör redan bankkontot Sparkonto (••7466), ett annat bankkonto" in manual
    assert "ta bort det under Inställningar > Bokföring" in manual

  def test_names_the_unchecked_account_that_keeps_the_ledger_because_of_its_history(self) -> None:
    sentence = refusal("BANK_SELECTION_YIELD_HAS_HISTORY", parsed({}, {"ledger_account": "1930", "connection_live": True}))
    assert "Bokföringskonto 1930 hör till bankkontot Företagskonto (SEB ••7466), som inte synkas men har transaktioner" in sentence

  @pytest.mark.parametrize(
    "code",
    [
      "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES",
      "CASH_ACCOUNT_RETIREMENT_IDENTITY_CONFLICT",
      "CASH_ACCOUNT_RETIREMENT_STILL_LIVE",
      "CASH_ACCOUNT_LEDGER_CLAIMED",
      "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT",
      "BANK_SELECTION_YIELD_HAS_HISTORY",
    ],
  )
  def test_answers_in_swedish_without_dashes(self, code: str) -> None:
    sentence = refusal(code, parsed({"dependencies": ["invoice-reference"]}))
    assert "Inget sparades." in sentence
    assert not DASHES.search(sentence)
    assert "None" not in sentence

  def test_leaves_the_registry_sentence_standing_without_a_detail_or_for_another_code(self) -> None:
    assert named_selection_refusal("CASH_ACCOUNT_LEDGER_CLAIMED", None) is None
    assert named_selection_refusal("BANK_CONFIGURATION_CHANGED", parsed()) is None

  def test_lists_several_contested_ledgers_in_one_sentence(self) -> None:
    sentence = ledger_synced_elsewhere_message(
      [{"ledger": "1930", "label": "bankkontot Företagskonto (SEB ••7466)"}, {"ledger": "1935", "label": "bankkontot Sparkonto"}]
    )
    assert "1930 av bankkontot Företagskonto (SEB ••7466) och 1935 av bankkontot Sparkonto" in sentence
    assert not DASHES.search(sentence)


@pytest.mark.parametrize("rpc", [configuration.save_bank_account_selection_rpc, psd2.promote_psd2_cash_account], ids=lambda f: f.__name__)
def test_every_selection_refusal_the_save_raises_is_registered(rpc: Callable[..., Any]) -> None:
  """An unregistered name is answered "Förfrågan innehåller ogiltiga uppgifter", which is how crm#1021 reached the user. The
  TS read the newest SQL definition; here the port of each function is read."""
  refusals = re.findall(r'CashAccountRpcError\(\s*"([A-Z_]+)", "(?:23514|23505)"', inspect.getsource(rpc))
  assert refusals
  assert [name for name in refusals if not has_error_entry(name)] == []
