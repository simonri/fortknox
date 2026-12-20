"""src/lib/documents/inbox-bank-match.ts against the TS (recorded with docs/port/tools/parity/run.mjs at the pin): the
stored proposal's source key, and the bases (RULE_LINK_BASES, the bookkeeping value stub) and evidence levels it
accepts."""

from typing import Any

from api.documents.inbox_bank_match import bank_match_source_key, is_bank_match_basis, is_bank_match_evidence_level


def test_the_source_key_is_the_ts_key(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(bank_match_source_key, parity_fixture("documents/bank_match_source_key.expected.json.gz"))


def test_the_bases_and_the_evidence_levels_are_the_ts_values(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(is_bank_match_basis, parity_fixture("documents/bank_match_is_basis.expected.json.gz"))
  assert_parity(is_bank_match_evidence_level, parity_fixture("documents/bank_match_is_evidence_level.expected.json.gz"))
