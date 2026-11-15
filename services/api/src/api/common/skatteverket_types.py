"""Port of Accounted's src/types/skatteverket.ts (imported there as `@/types/skatteverket`).

Skatteverket data shapes used by core UI (the /transactions page lives in core, but renders skattekonto rows
alongside bank tx). The DB table `skattekonto_transactions` lives in core migrations even when the skatteverket
extension is disabled: the extension only owns the API that populates it. Keeping these types in core means
components can render the table's shape without depending on the extension module.

If skatteverket is disabled, the API returns 503 and the UI just sees an empty list: the types remain valid
descriptors of the schema.

Same convention as api.common.shared_types (DECISIONS 2026-11-15, platform.api.07): an interface is a `TypedDict`,
`?` is `NotRequired`, `| null` is `| None`, `extends` is TypedDict inheritance, an inline object type is a TypedDict
named <Owner><Field> declared just above its owner, and TS `number` is `Decimal` for money (the Numeric(14, 2)
belopp columns) and `int` for ids, voucher numbers and counts. Pinned to the TS compiler's view of the file by
tests/parity/platform/test_parity_shared_types.py.
"""

from decimal import Decimal
from typing import Literal, NotRequired, TypedDict


class StoredSkattekontoTransaction(TypedDict):
  """Row shape for the `skattekonto_transactions` table (DB -> app)."""

  id: str
  company_id: str
  transaktionsidentitet: int | None
  dedup_key: str
  transaktionsdatum: str
  forfallodatum: str | None
  ranteberakningsdatum: str | None
  transaktionstext: str
  belopp_skatteverket: Decimal
  belopp_kronofogden: Decimal | None
  status: Literal["booked", "upcoming"]
  journal_entry_id: str | None
  # User's explicit "hide from the work list, never going to book it". Mirrors transactions.is_ignored; an ignored
  # row never has a journal_entry_id (DB CHECK, migration 20260819200000).
  is_ignored: bool
  source: Literal["api", "file_import"]
  file_import_id: str | None
  imported_at: str
  updated_at: str
  # Best exact-twin verifikat proposed by the sync (migration 20260823120000). A proposal, never a link:
  # journal_entry_id is the only link. Optional on the type because rows fetched with a narrower select omit it.
  suggested_journal_entry_id: NotRequired[str | None]
  suggested_at: NotRequired[str | None]


class SkattekontoMatchSuggestion(TypedDict):
  """Single best candidate verifikat for an unmatched SKV row.

  Attached by the `/skattekonto/transaktioner` endpoint when exactly one strong match exists, so the UI can offer a
  one-click "koppla till A12" hint instead of forcing the user to open the full Matcha-dialog.
  """

  journal_entry_id: str
  voucher_number: int | None
  voucher_series: str | None
  entry_date: str
  description: str
  status: Literal["draft", "posted", "reversed"]


class SkattekontoBookingSuggestion(TypedDict):
  """The deterministic counter-account a "Bokför" on this row would use, resolved from `skattekonto_rules`
  server-side.

  Lets the list show what a booking will do ("Bokförs mot 8314 Skattefria ränteintäkter") and drives bulk-booking
  eligibility. `account_name` comes from the BAS reference and may be null for custom accounts; `label` is the
  matched rule's label.
  """

  account: str
  account_name: NotRequired[str | None]
  label: NotRequired[str | None]


class SkattekontoTransactionWithSuggestion(StoredSkattekontoTransaction):
  """API response variant: stored row plus optional auto-match suggestion.

  `match_suggestion` is optional because kommande/upcoming rows skip the enrichment step entirely (no journal entry
  can match a future event). `booking_suggestion` is likewise only computed for unbooked genomförda rows: absent
  means "not computed", None means "no rule matched".
  """

  match_suggestion: NotRequired[SkattekontoMatchSuggestion | None]
  booking_suggestion: NotRequired[SkattekontoBookingSuggestion | None]
  # Why booking_suggestion is null despite a rule matching the text. 'requires_employer': the matched rule is
  # employer-gated and this is an enskild firma without employer_registered, so "Avdragen skatt" is most likely the
  # owner's private A-skatt, not the firm's payroll liability. The UI shows a distinct hint instead of the generic
  # "no rule matched".
  booking_gate: NotRequired[Literal["requires_employer"] | None]


class SkattekontoLedgerTwinCombinedWith(TypedDict):
  """One of the other open same-day rows a combined-candidate verifikat carries together with the row."""

  id: str
  transaktionsdatum: str
  transaktionstext: str
  belopp_skatteverket: Decimal


class SkattekontoLedgerTwin(TypedDict):
  """A live verifikat that already carries a Skatteverket event on 1630.

  A candidate the match flow offers for the row (exact amount and side, inside the match window, not cancelled by a
  storno pair). Booking the row would record the event a second time, so the booking refuses with
  LEDGER_TWIN_EXISTS and names these instead.
  """

  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str
  status: Literal["draft", "posted", "reversed"]
  # Present when the verifikat carries the event together with these other open same-day rows (a combined
  # candidate): linking links all of them.
  combined_with: NotRequired[list[SkattekontoLedgerTwinCombinedWith]]


class SkattekontoBatchRowResult(TypedDict):
  """Per-row outcome from POST /skattekonto/transaktioner/bokfor-batch.

  `journal_entry_id` is present on success AND on COMMIT_FAILED (the draft was created and stays linked; only the
  commit step failed). `ledger_twins` is present on LEDGER_TWIN_EXISTS.
  """

  id: str
  ok: bool
  journal_entry_id: NotRequired[str]
  voucher_number: NotRequired[int | None]
  voucher_series: NotRequired[str | None]
  error_code: NotRequired[
    Literal[
      "NO_COUNTER_ACCOUNT",
      "NO_FISCAL_PERIOD",
      "PERIOD_LOCKED",
      "ALREADY_BOOKED",
      "NOT_SETTLED",
      "ROW_IGNORED",
      "TRANSACTION_NOT_FOUND",
      "LEDGER_TWIN_EXISTS",
      "COMMIT_FAILED",
      "UNKNOWN",
    ]
  ]
  error_message: NotRequired[str]
  ledger_twins: NotRequired[list[SkattekontoLedgerTwin]]


class SkattekontoBatchResultSummary(TypedDict):
  total: int
  succeeded: int
  failed: int


class SkattekontoBatchResult(TypedDict):
  """Response envelope body for the bokfor-batch endpoint."""

  results: list[SkattekontoBatchRowResult]
  summary: SkattekontoBatchResultSummary
