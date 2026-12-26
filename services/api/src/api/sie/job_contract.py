"""The SIE import job's limits (SIE_LIMITS of src/lib/import/sie-job-contract.ts; the rest of that file is
import_export.api.11's)."""

from typing import Final

FILE_BYTES: Final = 50 * 1024 * 1024
FILE_VOUCHERS: Final = 150_000
CHUNK_VOUCHERS: Final = 200
CHUNK_LINES: Final = 2_000
CHUNK_BYTES: Final = 1024 * 1024
