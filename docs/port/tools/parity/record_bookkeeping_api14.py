"""Re-record the parity pins of bookkeeping.api.14's pure functions.

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api14.py   # writes the *.expected.json.gz files

Covers bank-line-business-events.ts (bankLineBookingBusinessEvent, inboxItemBookingBusinessEvent,
ownRowsStornoBusinessEvent) over a grid of amounts, currencies, SEK ladders, documents and link bases, and bank-leg.ts'
mappingRuleAccount over every pair of a small account corpus. The grids are fixed, so a re-record against the same
Accounted commit reproduces the files byte for byte.
"""

import tempfile
from itertools import product
from pathlib import Path

from record_bookkeeping_delta19_owner_values import OUT, record

BASES: list[object] = [
  None,
  {"link_basis": "user_created", "link_evidence": None},
  {"link_basis": "agent_proposed_human_approved", "link_evidence": {"pending_operation_id": "op-1", "score": 0.5}},
  {"link_basis": "system_derived", "link_evidence": {"score": 1}},
]
AMOUNTS = [-250.5, 0, 0.01, 1234.565, -99999.99]
SEK = [(None, None), (-2800.005, None), (None, 11.2345), (None, 0), (0, 10)]
CONTEXTS: list[dict[str, object]] = [
  {**({"linkBasis": basis} if basis else {}), **({"inboxItemId": "in-1"} if inbox else {}), **({"documentId": doc} if doc else {})}
  for basis, inbox, doc in product(BASES, (False, True), (None, "doc-1"))
]
ACCOUNTS = ["1930", "1940", "1686", "2890", "3001", "6212", "", "19300", None]


def main() -> None:
  bank = [
    [{"id": "tx-1", "date": "2026-03-10", "amount": amount, "currency": currency, "amount_sek": sek, "exchange_rate": rate, "document_id": doc}, context]
    for amount, currency, (sek, rate), doc, context in product(AMOUNTS, ("SEK", "eur", None), SEK, (None, "doc-tx"), CONTEXTS)
  ]
  inbox = [["in-9", "2026-04-01", context] for context in CONTEXTS]
  storno = [[{"type": kind, "id": "x-1"}, "2026-04-02", basis] for kind in ("transaction", "inbox_item") for basis in BASES[1:]]
  rules = [[{"debit_account": d, "credit_account": c}] for d, c in product(ACCOUNTS, ACCOUNTS)]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    events = "src/lib/bookkeeping/bank-line-business-events.ts"
    record(events, "bankLineBookingBusinessEvent", bank, OUT / "api14_bank_line_booking_event.expected.json.gz", t)
    record(events, "inboxItemBookingBusinessEvent", inbox, OUT / "api14_inbox_item_booking_event.expected.json.gz", t)
    record(events, "ownRowsStornoBusinessEvent", storno, OUT / "api14_own_rows_storno_event.expected.json.gz", t)
    record("src/lib/bookkeeping/bank-leg.ts", "mappingRuleAccount", rules, OUT / "api14_mapping_rule_account.expected.json.gz", t)


if __name__ == "__main__":
  main()
