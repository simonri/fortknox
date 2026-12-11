"""Hard blocks on booking (accounted#130): the rule writers, the reviewed commit and the matching
(src/lib/booking-review/rules.ts and match.ts, src/lib/bookkeeping/booking-review-commit.ts, and the python_service
RPCs save_booking_review_rule, archive_booking_review_rule and commit_reviewed_journal_entry of migration
20261031150000 with their helpers booking_review_vat_classes and grant_counterparty_key).

Stubs (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_booking_review_rules.py); bookkeeping.api.13
ports them with src/lib/booking-review. The refusals are the RPCs' RAISEs: an exception whose message starts with the
code (BOOKING_REVIEW_RULE_FORBIDDEN, ...) and whose `code` is the SQLSTATE, as api.bookkeeping.journal_rpc.RpcError.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from api.common.port_stub import PortStub

type BookingReviewVatClass = Literal["standard_25", "reduced_12", "reduced_6", "reverse_charge", "none"]


async def save_booking_review_rule(
  session: Any,
  company_id: UUID | str,
  accounts: Sequence[str] | None = None,
  counterparty: str | None = None,
  amount_from_sek: Decimal | int | None = None,
  vat_treatment: str | None = None,
  note: str | None = None,
  supersedes: UUID | str | None = None,
) -> dict[str, Any]:
  """`save_booking_review_rule(...)`: `{ok, id, rule_id, version, superseded_id}`, by an owner or admin of the
  company from a signed-in session, logged to audit_log."""
  raise PortStub("supabase/migrations/20261031150000_*.sql:save_booking_review_rule")


async def archive_booking_review_rule(session: Any, company_id: UUID | str, rule_id: UUID | str) -> dict[str, Any]:
  """`archive_booking_review_rule(p_company_id, p_rule_id)`: `{ok, id, rule_id, version}` of the archived version."""
  raise PortStub("supabase/migrations/20261031150000_*.sql:archive_booking_review_rule")


async def commit_reviewed_journal_entry(
  session: Any,
  company_id: UUID | str,
  entry_id: UUID | str,
  reviewer_id: UUID | str | None = None,
  rubric_version: str | None = None,
  actor_label: str | None = None,
) -> dict[str, int]:
  """`commit_reviewed_journal_entry(...)`: a person's reviewed commit, stamped in booking_review_stamps in the same
  transaction; `{voucher_number}`. The session's user reviews; the user-less server path names the reviewer."""
  raise PortStub("supabase/migrations/20261031150000_*.sql:commit_reviewed_journal_entry")


def vat_classes_from_lines(lines: Sequence[Mapping[str, Any]]) -> list[BookingReviewVatClass]:
  """match.ts vatClassesFromLines (booking_review_vat_classes in SQL): the VAT classes a verifikat's lines carry."""
  raise PortStub("src/lib/booking-review/match.ts:vatClassesFromLines")


def grant_counterparty_key(merchant_name: str | None, original_description: str | None, description: str | None) -> str:
  """match.ts grantCounterpartyKey (grant_counterparty_key in SQL): a bank row's counterparty identity, '' for none."""
  raise PortStub("src/lib/booking-review/match.ts:grantCounterpartyKey")
