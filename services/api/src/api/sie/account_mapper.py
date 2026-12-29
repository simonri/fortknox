"""The account mapping engine (port of src/lib/import/account-mapper.ts): an SIE file's accounts onto the company's chart.
Exact number match first, then an account in the BAS range is carried over under its own number; anything else is the
user's to map.

A mapping is `{sourceAccount, sourceName, targetAccount, targetName, confidence, matchType, isOverride}`. How the mapping
step names a match (resolveAccountMatch) and a user's override (applyMappingOverride) are the web's:
apps/web/src/lib/import/account-mapper.ts."""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Final

type AccountMapping = dict[str, Any]

_GROUP_HEADER_REDIRECTS: Final = {"2640": "2641"}
"""BAS group headers not meant for direct posting, to their posting sub-account: Ingående moms to Debiterad ingående moms."""


def is_group_header_redirect(source_account: str, target_account: str) -> bool:
  return _GROUP_HEADER_REDIRECTS.get(source_account) == target_account


def is_system_account(account_number: str) -> bool:
  """A source system's internal account (Fortnox 0099): left out of the import rather than mapped."""
  return re.fullmatch(r"0[0-9]{3}", account_number) is not None


def is_valid_bas_range(account_number: str) -> bool:
  """1000-8999, the auto-create boundary: such a source account can always be carried into the chart under its own number.
  Outside it (class 9, 5-digit numbers) the user must pick a target."""
  return re.fullmatch(r"[1-8][0-9]{3}", account_number) is not None


def _mapping(source: Mapping[str, Any], target: str, target_name: str, confidence: float, match_type: str) -> AccountMapping:
  return {
    "sourceAccount": source["number"],
    "sourceName": source["name"],
    "targetAccount": target,
    "targetName": target_name,
    "confidence": confidence,
    "matchType": match_type,
    "isOverride": False,
  }


def suggest_mappings(
  source_accounts: Sequence[Mapping[str, Any]], bas_accounts: Sequence[Mapping[str, Any]], existing_mappings: Sequence[Mapping[str, Any]] | None = None
) -> list[AccountMapping]:
  """A mapping for every source account, least confident first. `existing_mappings` are the company's saved sie_account_mappings
  rows: they remember which target was chosen, never the source name, which belongs to the file being imported now (a source
  system does rename an account between fiscal years)."""
  targets: dict[str, Mapping[str, Any]] = {}
  for account in bas_accounts:
    targets.setdefault(account["account_number"], account)
  saved = {row["source_account"]: row for row in existing_mappings or ()}

  def match(source: Mapping[str, Any]) -> AccountMapping:
    number = source["number"]
    if override := saved.get(number):
      chosen = override["target_account"]
      return {
        "sourceAccount": number,
        "sourceName": source["name"] or override["source_name"] or "",
        "targetAccount": chosen,
        "targetName": targets.get(chosen, {}).get("account_name") or chosen,
        "confidence": override["confidence"],
        "matchType": override["match_type"],
        "isOverride": True,
      }
    if number in targets:
      target = targets.get(_GROUP_HEADER_REDIRECTS.get(number, number)) or targets[number]
      return _mapping(source, target["account_number"], target["account_name"], 1.0, "exact")
    # A standard sub-account outside our reference (1241 Personbilar), or one a source system kept outside BAS (4599). A
    # missing name is no reason to refuse: an account only #TRANS or #IB names arrives nameless, and the importer calls it
    # "Konto <nr>" (#2212).
    if is_valid_bas_range(number):
      return _mapping(source, number, source["name"], 0.7, "bas_range")
    return _mapping(source, "", "", 0, "manual")

  return sorted(map(match, source_accounts), key=lambda mapping: mapping["confidence"])


def validate_mappings(mappings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  unmapped = [mapping["sourceAccount"] for mapping in mappings if not mapping["targetAccount"]]
  return {
    "valid": not unmapped,
    "unmappedAccounts": unmapped,
    "lowConfidenceAccounts": [mapping["sourceAccount"] for mapping in mappings if is_low_confidence_mapping(mapping)],
  }


def mappings_to_map(mappings: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """Source account to target account, of the mapped ones."""
  return {mapping["sourceAccount"]: mapping["targetAccount"] for mapping in mappings if mapping["targetAccount"]}


def is_low_confidence_mapping(mapping: Mapping[str, Any]) -> bool:
  """A mapped row a person should look at. One threshold for every step (#2539)."""
  return bool(mapping["targetAccount"]) and mapping["confidence"] < 0.7


def get_mapping_stats(mappings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  confidences = [float(mapping["confidence"]) for mapping in mappings if mapping["targetAccount"]]
  by_type = Counter(mapping["matchType"] for mapping in mappings)
  total = 0.0
  for confidence in confidences:
    total += confidence
  return {
    "total": len(mappings),
    "mapped": len(confidences),
    "unmapped": len(mappings) - len(confidences),
    "exact": by_type["exact"],
    "basRange": by_type["bas_range"],
    "name": by_type["name"],
    "class": by_type["class"],
    "manual": by_type["manual"],
    "lowConfidence": sum(map(is_low_confidence_mapping, mappings)),
    "averageConfidence": total / len(confidences) if confidences else 0,
  }
