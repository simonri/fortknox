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

from api.bookkeeping.rot_rut_entries import RotRutPayoutLeg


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


class SkattekontoBookingSuggestionRotRutPayout(TypedDict):
  request_id: str
  request_name: str
  leg: RotRutPayoutLeg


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
  # A VAT refund that clears 1650 within 1 kr: the refund minus the receivable, booked as a third line on 3740
  # (positive = credit 3740). The counter account then takes the receivable. Absent otherwise.
  ore_rounding: NotRequired[Decimal]
  # Kontantmetodens two steps (#93): the set-off is the payout of this begäran, received on the skattekonto. Booking it
  # posts the payout's own lines (buildRotRutPayoutLines: Skatteverket's share as försäljning and utgående moms, 1513
  # for any part already on it) and marks the begäran paid. Absent otherwise.
  rot_rut_payout: NotRequired[SkattekontoBookingSuggestionRotRutPayout]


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
  """One of the other open rows, of the same day or the days around it, a combined-candidate verifikat carries
  together with the row."""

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
  # Present when the verifikat carries the event together with these other open rows, of the same day or the days
  # around it (a combined candidate): linking links all of them.
  combined_with: NotRequired[list[SkattekontoLedgerTwinCombinedWith]]


class SkattekontoLedgerCoverInfoEntry(SkattekontoLedgerTwin):
  """A covering verifikat with the amount of it no row is linked to yet (the TS's `SkattekontoLedgerTwin &
  { open_amount: number }`)."""

  open_amount: Decimal


class SkattekontoLedgerCoverInfo(TypedDict):
  """Unbooked Skatteverket rows that the ledger already holds through verifikat on 1630 no row is linked to.

  Typically one summarised year-end or month-end verifikat (crm#1043). The reconciliation proves it with arithmetic,
  never a guess (findLedgerCoverPoint): up to `through_date` those verifikat sum exactly to the open rows
  ('events_equal'), or 1630 already equals Skatteverket although the rows are unbooked ('ledger_agrees', the rest of
  the verifikat being events from before the fetched history). Booking such a row would record it a second time, so
  the booking refuses with LEDGER_COVER_EXISTS and names these instead; the rows are linked to the verifikat (with a
  remainder when the sums differ).

  'planned_link' is the same refusal for a row the ledger plan assigns to one verifikat (PH 171), whatever its date:
  that verifikat holds exactly this row and the other rows in `event_ids`, and the reconciliation proposes the link.
  `through_date` is then the latest date of the link.
  """

  # The skattekonto account the covering verifikat are on: 1630, or 2012 for an enskild firma that runs it there.
  account_number: str
  through_date: str
  kind: Literal["events_equal", "ledger_agrees", "planned_link"]
  # Open rows up to through_date, this one included ('planned_link': the rows of the link).
  event_count: int
  event_total: Decimal
  # 'planned_link' only: every row of the link, this one included.
  event_ids: NotRequired[list[str]]
  # The covering verifikat, largest open amount first (at most 5).
  entries: list[SkattekontoLedgerCoverInfoEntry]
  entry_count: int


class SkattekontoBatchRowResult(TypedDict):
  """Per-row outcome from POST /skattekonto/transaktioner/bokfor-batch.

  `journal_entry_id` is present on success AND on COMMIT_FAILED (the draft was created and stays linked; only the
  commit step failed). `ledger_twins` is present on LEDGER_TWIN_EXISTS, `ledger_cover` on LEDGER_COVER_EXISTS,
  `ledger_direct` on LEDGER_DIRECT_EXISTS: the bank verifikat without any skattekonto line that already book the
  event (PH 171). They cannot be linked; the row is left unbooked or booked anyway with a reason.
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
      "LEDGER_COVER_EXISTS",
      "LEDGER_DIRECT_EXISTS",
      "COMMIT_FAILED",
      "UNKNOWN",
    ]
  ]
  error_message: NotRequired[str]
  ledger_twins: NotRequired[list[SkattekontoLedgerTwin]]
  ledger_cover: NotRequired[SkattekontoLedgerCoverInfo]
  ledger_direct: NotRequired[list[SkattekontoLedgerTwin]]


class SkattekontoBatchResultSummary(TypedDict):
  total: int
  succeeded: int
  failed: int


class SkattekontoBatchResult(TypedDict):
  """Response envelope body for the bokfor-batch endpoint."""

  results: list[SkattekontoBatchRowResult]
  summary: SkattekontoBatchResultSummary
