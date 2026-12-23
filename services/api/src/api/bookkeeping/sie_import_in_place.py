"""Whether an SIE import is in place: the year's import stands in the ledger as it was written (port of
src/lib/bookkeeping/sie-import-in-place.ts). One definition for every reader that gates on it.

sie_imports carries two lifecycles. job_state is the durable job's state machine. status is the column from before durable
jobs, and on a job row it says less: it stays 'completed' while the import is being undone, and a stopped reviewed
duplicate repair writes 'completed' too. A row is in place when both agree: status is 'completed' (all a legacy row,
job_state NULL, has), and it has no job or its job is a completed import (job_kind 'import'). job_state alone would read
the few job rows a fiscal-year reset marked status 'undone' as in place again, so status stays in the definition.
"""

SIE_IMPORT_IN_PLACE_SQL = "(status = 'completed' AND (job_state IS NULL OR (job_state = 'completed' AND job_kind = 'import')))"
"""whereSieImportInPlace, as a condition on a query of sie_imports."""
