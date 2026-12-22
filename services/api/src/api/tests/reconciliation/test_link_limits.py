"""src/lib/reconciliation/__tests__/link-limits.test.ts: the bounds of a links request, one cap on every door."""

from typing import Any
from uuid import uuid4

from api.common.api_schemas.banking import MatchBatchSchema
from api.common.api_schemas.periods import BankLinkSchema
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT, MAX_LINK_REQUEST_ENTRIES, MAX_ROWS_PER_REQUEST
from api.reconciliation.schemas import ReconciliationLinksBodyFields, ReconciliationPairSchema
from api.tests.platform.api_schemas_helpers import issues, ok

# Ärenden Skatteverket takes in one ROT/RUT begäran file (lib/invoices/rot-rut-file.ts).
ARENDEN_PER_BEGARAN = 100


def ids(n: int) -> list[str]:
  return [str(uuid4()) for _ in range(n)]


def split(n: int) -> dict[str, Any]:
  """One bank row split over `n` verifikat."""
  return {"external_ids": ids(1), "journal_entry_ids": ids(n)}


def batch(n: int) -> dict[str, Any]:
  return {"allocations": [{"kind": "customer_invoice", "invoice_id": i, "amount": 500} for i in ids(n)]}


def link(n: int) -> dict[str, Any]:
  return {"transaction_id": str(uuid4()), "allocations": [{"journal_entry_id": i, "amount": 500} for i in ids(n)]}


class TestReconciliationPairSchemaLimits:
  def test_accepts_one_bank_row_split_over_max_bank_row_split_verifikat_with_explicit_allocations_too(self) -> None:
    # crm#1144
    pair = split(MAX_BANK_ROW_SPLIT)
    assert ok(ReconciliationPairSchema, pair)
    allocations = [{"journal_entry_id": i, "amount": 500} for i in pair["journal_entry_ids"]]
    assert ok(ReconciliationPairSchema, {**pair, "allocations": allocations})

  def test_refuses_a_split_over_one_verifikat_more(self) -> None:
    assert not ok(ReconciliationPairSchema, split(MAX_BANK_ROW_SPLIT + 1))

  def test_keeps_the_outside_side_of_an_n_1_pair_at_50_rows_only_the_split_was_raised(self) -> None:
    assert ok(ReconciliationPairSchema, {"external_ids": ids(50), "journal_entry_ids": ids(1)})
    assert not ok(ReconciliationPairSchema, {"external_ids": ids(51), "journal_entry_ids": ids(1)})


class TestOneSkatteverketTransfer:
  """crm#1297"""

  def test_pays_three_bundled_begaran_one_invoice_per_buyer_in_one_batch_match(self) -> None:
    assert ok(MatchBatchSchema, batch(3 * ARENDEN_PER_BEGARAN))

  def test_keeps_a_full_batch_verifikat_readable_in_one_select_two_lines_per_invoice_and_the_bank_line(self) -> None:
    assert 2 * MAX_BANK_ROW_SPLIT + 1 <= MAX_ROWS_PER_REQUEST
    assert 2 * (MAX_BANK_ROW_SPLIT + 1) + 1 > MAX_ROWS_PER_REQUEST

  def test_holds_one_cap_on_every_door_the_batch_match_and_the_bank_link(self) -> None:
    assert ok(MatchBatchSchema, batch(MAX_BANK_ROW_SPLIT))
    assert not ok(MatchBatchSchema, batch(MAX_BANK_ROW_SPLIT + 1))
    assert ok(BankLinkSchema, link(MAX_BANK_ROW_SPLIT))
    assert not ok(BankLinkSchema, link(MAX_BANK_ROW_SPLIT + 1))


class TestLinksRequestTotal:
  def test_accepts_max_link_request_entries_verifikat_across_the_pairs_of_one_request(self) -> None:
    # The TS's MAX_LINK_REQUEST_ENTRIES / MAX_BANK_ROW_SPLIT is no whole number: Array.from floors the length.
    count = MAX_LINK_REQUEST_ENTRIES // MAX_BANK_ROW_SPLIT
    assert ok(ReconciliationLinksBodyFields, {"pairs": [split(MAX_BANK_ROW_SPLIT) for _ in range(count)]})

  def test_refuses_a_request_whose_pairs_name_more_verifikat_than_that_in_all(self) -> None:
    count = MAX_LINK_REQUEST_ENTRIES // MAX_BANK_ROW_SPLIT + 1
    got = issues(ReconciliationLinksBodyFields, {"pairs": [split(MAX_BANK_ROW_SPLIT) for _ in range(count)]})
    assert got[0].message == f"Högst {MAX_LINK_REQUEST_ENTRIES} verifikat per anrop, sammanlagt över alla par."
