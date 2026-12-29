"""Where an SIE file's accounts are booked, against Accounted's
(docs/port/tools/parity/record_import_export_preview_mappings.py)."""

from decimal import Decimal
from typing import Any

from api.sie.parser import parse_sie_file
from api.sie.preview_mappings import remapped_sie_accounts, remapped_sie_accounts_text, suggest_sie_mappings
from api.sie.used_accounts import only_used_sie_mappings


def _decide(content: str, targets: list[dict[str, Any]], stored: list[dict[str, Any]], narrow: bool) -> dict[str, Any]:
  parsed = parse_sie_file(content)
  accounts = [account for account in parsed["accounts"] if not account["number"].startswith("0")]
  decided = suggest_sie_mappings(parsed, targets, stored, accounts if narrow else None)
  remapped = remapped_sie_accounts(parsed, decided["mappings"])
  return {
    **decided,
    "mappings": [{**mapping, "confidence": Decimal(str(mapping["confidence"]))} for mapping in decided["mappings"]],
    "onlyUsed": [mapping["sourceAccount"] for mapping in only_used_sie_mappings(parsed, decided["mappings"])],
    "remapped": remapped,
    "text": remapped_sie_accounts_text(remapped, 3),
  }


def test_books_a_files_accounts_where_accounted_does(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_decide, parity_fixture("import_export/preview_mappings.expected.json.gz"))
