"""The contract of a provider migration job (src/lib/providers/migration-contract.ts): the parts the API reads. The
wizard's own half (messages, progress) is apps/web/src/lib/providers/migration-contract.ts; the rest is
import_export.api.14's."""

from typing import Final

MIGRATION_RESOURCES: Final = ("customers", "suppliers", "salesInvoices", "supplierInvoices")

MIGRATION_ISSUE_PHASES: Final = ("import", "link", "reconcile", "settle")
"""The phase a record stopped in. 'import' means it is not in Fortknox at all."""

_TRANSIENT_ISSUE_CODES: Final = frozenset({"MIGRATION_DETAIL_RETRY", "MIGRATION_RETRY", "MIGRATION_LINK_RESULT_MISSING", "40001", "40P01", "55P03", "57014"})
"""Record-level codes a plain retry can clear on its own: a detail fetch that ran out of attempts, or a write that lost to
a concurrent one. Every other code is a verdict on the record's data, and gets the same verdict on every retry."""


def is_transient_issue_code(code: str | None) -> bool:
  return code in _TRANSIENT_ISSUE_CODES


def migration_retry_seconds(failures: int) -> int:
  """The backoff before the next try of a job that failed `failures` times in a row: 15 s doubling to 15 minutes."""
  return min(900, 15 * 2 ** min(max(0, failures - 1), 6))
