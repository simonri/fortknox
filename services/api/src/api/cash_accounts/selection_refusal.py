"""The sentence a refused bank-picker save answers with, naming the bank account the refusal is about (port of
src/lib/cash-accounts/selection-refusal.ts, crm#1021; ported early by banking.delta.07).

save_bank_account_selection and promote_psd2_cash_account raise their refusals by name; the ones about another row carry a
DETAIL that identifies it (api.cash_accounts.manage.cash_account_refusal_detail). Here the detail becomes a Swedish
sentence that names the account and says what to do. Without a usable detail the registry's generic sentence stands.
"""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim

_BAS_LEDGER = re.compile(r"19[0-9]{2}")
_SPACES = js_re(r"\s+", "g")

_PICKER_PATH = "Inställningar > Kopplingar > Bank, tre punkter vid den banken, Välj konton"


def _text(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


def parse_selection_refusal_detail(details: Any) -> dict[str, Any] | None:
  """parseSelectionRefusalDetail: `{ledger_account, cash_account: {id, ledger_account, name, iban_last4, currency,
  bank_name, connection_live}, dependencies}`, or None when the DETAIL is absent or not ours."""
  if not isinstance(details, str) or not js_trim(details).startswith("{"):
    return None
  try:
    detail = json.loads(details)
  except ValueError:
    return None
  if not isinstance(detail, dict):
    return None
  account = detail.get("cash_account")
  ledger = _text(detail.get("ledger_account"))
  if not ledger or not _BAS_LEDGER.fullmatch(ledger) or not isinstance(account, dict):
    return None
  account_id, account_ledger = _text(account.get("id")), _text(account.get("ledger_account"))
  if not account_id or not account_ledger:
    return None
  dependencies = detail.get("dependencies")
  return {
    "ledger_account": ledger,
    "cash_account": {
      "id": account_id,
      "ledger_account": account_ledger,
      "name": _text(account.get("name")),
      "iban_last4": _text(account.get("iban_last4")),
      "currency": _text(account.get("currency")),
      "bank_name": _text(account.get("bank_name")),
      "connection_live": account.get("connection_live") is True,
    },
    "dependencies": [d for d in dependencies if isinstance(d, str)] if isinstance(dependencies, list) else [],
  }


def iban_last4(iban: str | None) -> str | None:
  """ibanLast4: the last four characters of an IBAN as the database reports them."""
  normalized = _SPACES.sub("", iban or "").upper()
  return normalized[-4:] if normalized else None


def bank_account_label(account: Mapping[str, Any]) -> str:
  """bankAccountLabel: "bankkontot Företagskonto (SEB ••1234)", the name the account goes by ({name, bank_name,
  iban_last4}), its bank and the IBAN tail the bank list and the transactions page show."""
  name = _text(account.get("name"))
  tags = " ".join(t for t in (_text(account.get("bank_name")), f"••{account['iban_last4']}" if account.get("iban_last4") else None) if t)
  if name:
    return f"bankkontot {name} ({tags})" if tags else f"bankkontot {name}"
  return f"bankkontot {tags}" if tags else "ett annat bankkonto"


def _subject(label: str) -> str:
  return "Bankkontot" if label == "ett annat bankkonto" else label[0].upper() + label[1:]


def _list_join(parts: Sequence[str]) -> str:
  return "".join(parts) if len(parts) <= 1 else f"{', '.join(parts[:-1])} och {parts[-1]}"


def ledger_synced_elsewhere_message(holders: Sequence[Mapping[str, str]]) -> str:
  """ledgerSyncedElsewhereMessage: ledgers ({ledger, label}) another live bank connection syncs one of its accounts onto.
  Shared by the route's own pre-check and the database's refusal for the same case."""
  if len(holders) == 1:
    ledger, label = holders[0]["ledger"], holders[0]["label"]
    return (
      f"Bokföringskonto {ledger} används redan av {label}, ett annat bankkonto som hämtas via en annan bankkoppling. "
      + f"Inget sparades. Välj ett annat bokföringskonto, eller ge först det kontot ett annat bokföringskonto: {_PICKER_PATH}."
    )
  named = _list_join([f"{h['ledger']} av {h['label']}" for h in holders])
  return (
    f"Bokföringskontona används redan av bankkonton som hämtas via andra bankkopplingar: {named}. "
    + "Inget sparades. Välj andra bokföringskonton, eller ge först de kontona andra bokföringskonton: "
    + "Inställningar > Kopplingar > Bank, tre punkter vid respektive bank, Välj konton."
  )


_DEPENDENCY_PHRASES = {
  "invoice-configuration": "har betalningsuppgifter för fakturor",
  "invoice-default": "är förvalt betalkonto för fakturor",
  "invoice-reference": "står som betalkonto på fakturor",
  "reconciliation": "har avstämningar",
  "reconciliation-attachment": "har underlag bifogade till en avstämning",
}


def named_selection_refusal(code: str, detail: Mapping[str, Any] | None) -> str | None:
  """namedSelectionRefusal: the named sentence for a refusal `code` the selection save raised with `detail`, or None when
  the registry's generic sentence should stand."""
  if not detail:
    return None
  ledger = detail["ledger_account"]
  account = detail["cash_account"]
  label = bank_account_label(account)
  match code:
    case "CASH_ACCOUNT_LEDGER_CLAIMED":
      return (
        f"Bokföringskonto {ledger} används redan av {label}, som hämtas via en annan bankkoppling. Inget sparades. "
        + "Hämtas samma bankkonto via två kopplingar: koppla från den andra under Inställningar > Kopplingar > Bank och spara sedan här igen. "
        + "Annars väljer du ett annat bokföringskonto."
      )
    case "CASH_ACCOUNT_KEEPER_IDENTITY_CONFLICT":
      if account.get("connection_live"):
        return ledger_synced_elsewhere_message([{"ledger": ledger, "label": label}])
      return (
        f"Bokföringskonto {ledger} tillhör redan {label}, ett annat bankkonto (annat IBAN eller annan valuta). Inget sparades. "
        + "Välj ett annat bokföringskonto. Används det kontot inte längre kan du ta bort det under Inställningar > Bokföring "
        + "(Verifikationsserier per bankkonto) och sedan spara här igen."
      )
    case "BANK_SELECTION_YIELD_HAS_HISTORY":
      return (
        f"Bokföringskonto {ledger} hör till {label}, som inte synkas men har transaktioner eller används i fakturor eller avstämningar. "
        + "Inget sparades. Välj ett annat bokföringskonto, eller markera först det kontot under Välj konton för dess bank, "
        + f"ge det ett annat bokföringskonto och spara, och flytta sedan det här kontot till {ledger}."
      )
    case "CASH_ACCOUNT_RETIREMENT_HAS_DEPENDENCIES":
      origin = account["ledger_account"]
      reasons = list(dict.fromkeys(_DEPENDENCY_PHRASES.get(d, "används på annat håll") for d in detail["dependencies"]))
      why = _list_join(reasons) if reasons else "används på annat håll"
      return (
        f"{_subject(label)} kan inte flyttas från {origin} till {ledger} automatiskt, eftersom kontot på {origin} {why}. "
        + f"Inget sparades. Behåll {origin}, eller kontakta supporten så hjälper vi dig att flytta det."
      )
    case "CASH_ACCOUNT_RETIREMENT_IDENTITY_CONFLICT":
      return (
        f"{_subject(label)} på {account['ledger_account']} har ett annat IBAN eller en annan valuta än kontot du flyttar "
        + "och kan inte slås ihop med det automatiskt. Inget sparades. Välj ett annat bokföringskonto, eller kontakta supporten."
      )
    case "CASH_ACCOUNT_RETIREMENT_STILL_LIVE":
      return (
        f"{_subject(label)} hämtas fortfarande via en annan bankkoppling och kan inte slås ihop automatiskt. Inget sparades. "
        + "Koppla från den andra kopplingen under Inställningar > Kopplingar > Bank och spara sedan här igen."
      )
  return None
