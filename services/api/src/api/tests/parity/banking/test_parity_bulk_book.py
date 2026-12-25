"""banking.api.02's early port of src/lib/transactions/bulk-book.ts against Accounted (fixture from
docs/port/tools/parity/record_banking_bulk_book.py, oracle banking_bulk_book_oracle.ts: bulkBookTransactions' own
statements past its reads):

- the samlingsverifikat lines handed to bulk_book_transactions as p_new_entry: manual_entry_lines (roundOre, the
  merged bag) and template_entry_lines in both modes (the |amount| sum in doubles, parseFloat(...) || 0, roundOre,
  the '<label>: <txTag>' line_description), compared as built;
- the dry-run preview (dry_run_preview: the dates, direction, lead text, tx_sum / tx_sum_abs, the lines), compared as the
  JSON the client reads;
- bank_net_mismatch, the bank net the dry run asks the RPC's way.

The dimension policy that runs between the two needs the database and is not part of the recording (no account
dimension rules apply); test_bulk_book_dimension_policy.py covers it.
"""

import json
from dataclasses import replace
from decimal import Decimal
from typing import Any

from api.tests.port_manifest import behind_pin
from api.transactions.batch_endpoints import _json
from api.transactions.bulk_book import bank_net_mismatch, dry_run_preview, manual_business_line_test, manual_entry_lines, template_entry_lines


def bulk_book(
  body: dict[str, Any], txs: list[dict[str, Any]], template_lines: list[dict[str, Any]] | None, existing_entry_date: str | None, ledgers: list[str]
) -> Any:
  """bulk_book_transactions' branch dispatch past its reads, over the port's line builders and preview."""
  currency = "SEK"
  new_entry: dict[str, Any] | None = None
  if body.get("manual_lines") and body.get("entry_description"):
    new_entry = {
      "description": body["entry_description"],
      "lines": manual_entry_lines(body["manual_lines"], body.get("default_dimensions"), manual_business_line_test(ledgers)),
    }
  elif body.get("template_id") and body.get("mode") and body.get("entry_description"):
    new_entry = {
      "description": body["entry_description"],
      "lines": template_entry_lines(body["mode"], template_lines or [], txs, currency, body.get("default_dimensions")),
    }
  existing_je = str(body["existing_journal_entry_id"]) if body.get("existing_journal_entry_id") else None
  preview = dry_run_preview(body["tx_ids"], txs, currency, existing_je, existing_entry_date, new_entry, body.get("force"))
  wire = json.loads(_json({"data": preview}).body, parse_float=Decimal)["data"]
  return {"payload": new_entry, "preview": wire}


@behind_pin("files", "src/lib/bookkeeping/template-library.ts", "applyTemplate rounds half-öre with roundOre at the pin")
def test_bulk_book_lines_and_preview_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bulk_book, parity_fixture("banking/bulk_book_lines.expected.json.gz"))


def test_bulk_book_without_a_template_matches_ts(parity_fixture, assert_parity) -> None:
  """The manual, link and preview cases, which need nothing of bookkeeping's template library."""
  fixture = parity_fixture("banking/bulk_book_lines.expected.json.gz")
  cases = [case for case in fixture.cases if case.args[2] is None]
  assert len(cases) > 500
  assert_parity(bulk_book, replace(fixture, cases=cases))


def test_bank_net_mismatch_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bank_net_mismatch, parity_fixture("banking/bulk_book_bank_net.expected.json.gz"))
