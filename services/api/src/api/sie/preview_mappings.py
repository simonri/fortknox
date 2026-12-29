"""Where each account of an SIE file is booked, and what the preview says about it (port of
src/lib/import/sie-preview-mappings.ts; what the file uses is api.sie.used_accounts', and obsAccountsOf the web's:
apps/web/src/lib/import/sie-preview-mappings.ts)."""

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final

from api.common.invariants.account_number import is_account_number
from api.sie.account_mapper import AccountMapping, is_group_header_redirect, is_system_account, is_valid_bas_range, suggest_mappings
from api.sie.rc_basis_pairs import rc_basis_pairs_by_account
from api.sie.used_accounts import left_out_when_only_used, sie_used_accounts

type Parsed = Mapping[str, Any]
type Account = Mapping[str, Any]

_OBS: Final = {"targetAccount": "2999", "targetName": "OBS-konto", "confidence": 0.5, "matchType": "class", "isOverride": False}
"""BAS 2999 OBS-konto, where a source system's class 9 observation postings land."""


def suggest_sie_mappings(
  parsed: Parsed, targets: Sequence[Account], stored: Sequence[Mapping[str, Any]] | None = None, accounts: Sequence[Account] | None = None
) -> dict[str, Any]:
  """suggestSIEMappings: the one mapping decision every way in runs. `stored` mappings and `targets` only suggest; the
  file's own use then decides, so class 9 amounts go to 2999 also when an earlier import stored a 9xxx target or the chart
  holds one (#3312). `accounts` narrows which accounts get a mapping; use is always read from the whole file."""
  return prepare_sie_preview_mappings(parsed, suggest_mappings(parsed["accounts"] if accounts is None else accounts, targets, stored))


def _references(parsed: Parsed) -> Iterator[tuple[str, bool]]:
  """Every account a verifikat, a balance or an issue names, with whether it carries an amount there. Broader than
  sie_used_accounts: a balance of zero counts, and an object balance does not."""
  for voucher in parsed["vouchers"]:
    yield from ((line["account"], line["amount"] != 0) for line in voucher["lines"])
    corrections = voucher.get("corrections") or {}
    yield from ((line["account"], False) for line in (*(corrections.get("struck") or ()), *(corrections.get("added") or ())))
  for key in ("openingBalances", "closingBalances", "resultBalances"):
    yield from ((balance["account"], balance["amount"] != 0) for balance in parsed[key])
  yield from ((issue["account"], False) for issue in parsed["issues"] if issue.get("account"))


def _decide(mapping: AccountMapping, used: bool) -> AccountMapping:
  source, target = mapping["sourceAccount"], mapping["targetAccount"]
  if is_account_number(target) and (not used or is_valid_bas_range(target)):
    return mapping
  # An unused four-digit account of the company's own keeps its definition (#2605).
  if not used and is_account_number(source) and not target:
    return {**mapping, "targetAccount": source, "targetName": mapping["sourceName"]}
  # Class 9 with amounts is the source system's OBS-konto or an internal account (Fortnox and Visma 9999). On 2999 the
  # verifikat balance and the amount stays visible; the low confidence has the mapping step show it for review (crm#63).
  if used and re.fullmatch(r"9[0-9]{3}", source):
    return {**mapping, **_OBS}
  return {**mapping, "targetAccount": "", "targetName": "", "confidence": 0, "matchType": "manual"}


def prepare_sie_preview_mappings(parsed: Parsed, suggested: Sequence[AccountMapping]) -> dict[str, Any]:
  """prepareSIEPreviewMappings: the suggestions the file's use lets stand, and the definitions nothing in the file touches:
  those no chart can hold, those of the source system, the BAS accounts "only the accounts the file uses" (#63) leaves out
  and the company's own it keeps. Preview evidence: the job validates the file again."""
  references = list(_references(parsed))
  referenced, financial = {account for account, _ in references}, {account for account, amount in references if amount}

  untouched = [account for account in parsed["accounts"] if account["number"] not in referenced]
  archived_only = [account for account in untouched if not is_account_number(account["number"])]
  system = [account for account in untouched if is_account_number(account["number"]) and is_system_account(account["number"])]
  excluded = {account["number"] for account in (*archived_only, *system)}

  # How the file reports the reverse-charge basis beside an account decides whether its momskod may be prefilled (crm#1096).
  pairs = rc_basis_pairs_by_account(parsed["vouchers"])
  mappings: list[AccountMapping] = []
  for suggestion in suggested:
    source = suggestion["sourceAccount"]
    if source not in excluded:
      decided = _decide(suggestion, source in financial)
      mappings.append({**decided, "rcBasisPair": pairs[source]} if source in pairs else decided)

  used = sie_used_accounts(parsed)
  unused: list[Account] = []
  unused_own: list[Account] = []
  for mapping in mappings:
    source = mapping["sourceAccount"]
    if source not in used:
      (unused if left_out_when_only_used(source, used) else unused_own).append({"number": source, "name": mapping["sourceName"]})
  return {
    "mappings": mappings,
    "archivedOnlyAccounts": archived_only,
    "excludedSystemAccounts": system,
    "unusedAccounts": unused,
    "unusedOwnAccounts": unused_own,
  }


def remapped_sie_accounts(parsed: Parsed, mappings: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
  """remappedSIEAccounts: the used accounts booked on another number than the file's (crm#1684), `{source, target}`. The
  mapper never does that by itself, so each is somebody's choice and changes the reports: the ways in without a mapping
  page name them before the import. The redirect of a BAS group header (2640 to 2641) is no such choice."""
  used = sie_used_accounts(parsed)
  remapped = {
    source: target
    for source, target in ((mapping["sourceAccount"], mapping["targetAccount"]) for mapping in mappings)
    if target and target != source and source in used and not is_group_header_redirect(source, target)
  }
  return [{"source": source, "target": remapped[source]} for source in sorted(remapped)]


def remapped_sie_accounts_text(remapped: Sequence[Mapping[str, str]], limit: int = 20) -> str:
  """remappedSIEAccountsText: the Swedish sentence naming them."""
  shown = ", ".join(f"{pair['source']} → {pair['target']}" for pair in remapped[:limit])
  more = f" samt ytterligare {len(remapped) - limit}" if len(remapped) > limit else ""
  return (
    f"{len(remapped)} av filens konton bokförs på ett annat kontonummer än i filen ({shown}{more}). "
    + "Kontrollera att det är avsiktligt; annars ska kontot behålla sitt eget nummer."
  )
