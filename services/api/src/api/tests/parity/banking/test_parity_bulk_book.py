"""banking.api.02's early port of src/lib/transactions/bulk-book.ts against Accounted (fixture from
docs/port/tools/parity/record_banking_bulk_book.py, oracle banking_bulk_book_oracle.ts: bulkBookTransactions' own
statements past its reads):

- the samlingsverifikat lines handed to bulk_book_transactions as p_new_entry: manual_entry_lines (roundOre, the
  merged bag) and template_entry_lines in both modes (the |amount| sum in doubles, parseFloat(...) || 0, roundOre,
  the '<label>: <txTag>' line_description), compared as built;
- the dry-run preview (dry_run_preview: tx_sum / tx_sum_abs, the lines), compared as the JSON the client reads.

The dimension policy that runs between the two needs the database and is not part of the recording (no account
dimension rules apply); test_bulk_book_dimension_policy.py covers it.
"""

import json
from decimal import Decimal
from typing import Any

from api.transactions.batch_endpoints import _json
from api.transactions.bulk_book import dry_run_preview, manual_entry_lines, template_entry_lines


def bulk_book(body: dict[str, Any], txs: list[dict[str, Any]], template_lines: list[dict[str, Any]] | None) -> Any:
  """bulk_book_transactions' branch dispatch past its reads, over the port's line builders and preview."""
  currency = "SEK"
  new_entry: dict[str, Any] | None = None
  if body.get("manual_lines") and body.get("entry_description"):
    new_entry = {"description": body["entry_description"], "lines": manual_entry_lines(body["manual_lines"], body.get("default_dimensions"))}
  elif body.get("template_id") and body.get("mode") and body.get("entry_description"):
    new_entry = {
      "description": body["entry_description"],
      "lines": template_entry_lines(body["mode"], template_lines or [], txs, currency, body.get("default_dimensions")),
    }
  existing_je = str(body["existing_journal_entry_id"]) if body.get("existing_journal_entry_id") else None
  preview = dry_run_preview(txs, currency, existing_je, new_entry, body.get("force"))
  wire = json.loads(_json({"data": preview}).body, parse_float=Decimal)["data"]
  return {"payload": new_entry, "preview": wire}


def test_bulk_book_lines_and_preview_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bulk_book, parity_fixture("banking/bulk_book_lines.expected.json.gz"))
