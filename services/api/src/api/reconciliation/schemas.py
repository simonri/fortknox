"""Shared shapes of the account-keyed reconciliation surface (port of src/lib/reconciliation/schemas.ts, ported early by
reconciliation.api.01).

One engine, three doors: the dashboard routes, the public v1 API and the MCP tools all speak these shapes. The request
schemas are ZodModels (api.common.zod); the response shapes are TypedDicts, as api.common.shared_types does (RULINGS 2).

Account keys:
  bank:<cash_account_id>   one cash_accounts row (PSD2 or file-fed)
  skattekonto              the company's Skatteverket tax account (BAS 1630)
  manual:<account_number>  any other balance account: reconciled against a system specification (reskontra,
                           semesterskuld) or the balance the signer states from underlag
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import Field

from api.common.zod import OMIT, RefineCtx, ZBool, ZNumber, ZodModel, ZString, compile_js_regex, gte, lte, max_len, min_len, refine, regex, uuid, zod_refine
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT, MAX_LINK_REQUEST_ENTRIES

ACCOUNT_KEY_REGEX = r"^(bank:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|skattekonto|manual:\d{4})$"
_ACCOUNT_KEY = compile_js_regex(ACCOUNT_KEY_REGEX)

type AccountKeySchema = Annotated[ZString, regex(ACCOUNT_KEY_REGEX, "Ogiltig account_key")]

type ReconciliationKind = Literal["bank", "skattekonto", "manual"]


def is_account_key(value: Any) -> bool:
  """`AccountKeySchema.safeParse(value).success`."""
  return isinstance(value, str) and _ACCOUNT_KEY.search(value) is not None


type _Uuid = Annotated[ZString, uuid()]


class ReconciliationAllocation(ZodModel):
  journal_entry_id: _Uuid
  amount: ZNumber


class ReconciliationPairSchema(ZodModel):
  """One link request: outside rows against verifikat (N:1, on the skattekonto optionally with a remainder), one row
  against several verifikat (1:N: bank with optional allocations, skattekonto at the open amounts), or, on a bank
  account, NO outside rows and two or more verifikat that take each other out on the account (a wrong verifikat and the
  rättelse booked by hand)."""

  # Empty or omitted only for the ledger-only shape.
  external_ids: Annotated[list[_Uuid], max_len(50)] = Field(default_factory=list)
  # Up to MAX_BANK_ROW_SPLIT for a bank 1:N split; the other shapes carry one verifikat, or are capped by their engine.
  journal_entry_ids: Annotated[list[_Uuid], min_len(1), max_len(MAX_BANK_ROW_SPLIT)]
  # 1:N only: the signed slice per verifikat (the row's sign convention). Bank, omitted: each slice defaults to the
  # voucher's bank line. Skattekonto: must equal each verifikat's open amount on 1630.
  allocations: Annotated[list[ReconciliationAllocation], min_len(2), max_len(MAX_BANK_ROW_SPLIT)] = OMIT
  # Skattekonto only: link although the rows do not settle the verifikat's 1630 movement; what they do not explain
  # stays on the verifikat as its remainder.
  allow_remainder: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "ReconciliationPairSchema":
    ctx = RefineCtx()
    if not self.external_ids and len(self.journal_entry_ids) < 2:
      ctx.add("Ange minst en händelse i external_ids, eller minst två verifikat i journal_entry_ids som tar ut varandra på kontot.", ["external_ids"])
    ctx.done()
    return self


def _within_link_request_entries(pairs: list[Any]) -> bool:
  # A pair that failed its own validation arrives here raw; the count is only asked of a body that parsed, as in Zod.
  if not all(isinstance(p, ReconciliationPairSchema) for p in pairs):
    return True
  return sum(len(p.journal_entry_ids) for p in pairs) <= MAX_LINK_REQUEST_ENTRIES


LINKS_BODY_REFINEMENT_MESSAGE = "Ange pairs eller use_proposals: true."


class ReconciliationLinksBodyFields(ZodModel):
  """`reconciliationLinksBodyFields` with `reconciliationLinksBodyRefinement`: the links body must carry explicit pairs
  or opt into the persisted proposals."""

  pairs: Annotated[
    list[ReconciliationPairSchema],
    max_len(200),
    refine(_within_link_request_entries, f"Högst {MAX_LINK_REQUEST_ENTRIES} verifikat per anrop, sammanlagt över alla par."),
  ] = OMIT
  use_proposals: ZBool = OMIT
  confidence_threshold: Annotated[ZNumber, gte(0), lte(1)] = OMIT

  @zod_refine
  def _refine(self) -> "ReconciliationLinksBodyFields":
    ctx = RefineCtx()
    if not ((self.pairs and len(self.pairs) > 0) or self.use_proposals is True):
      ctx.add(LINKS_BODY_REFINEMENT_MESSAGE, [])
    ctx.done()
    return self


@dataclass(frozen=True, slots=True)
class ParsedAccountKey:
  """`{kind: 'bank', cashAccountId}` | `{kind: 'skattekonto'}` | `{kind: 'manual', accountNumber}`."""

  kind: ReconciliationKind
  cash_account_id: str | None = None
  account_number: str | None = None


def parse_account_key(key: str) -> ParsedAccountKey | None:
  if not is_account_key(key):
    return None
  if key == "skattekonto":
    return ParsedAccountKey("skattekonto")
  if key.startswith("bank:"):
    return ParsedAccountKey("bank", cash_account_id=key[len("bank:") :])
  return ParsedAccountKey("manual", account_number=key[len("manual:") :])


def bank_account_key(cash_account_id: str) -> str:
  return f"bank:{cash_account_id}"


SKATTEKONTO_ACCOUNT_KEY = "skattekonto"


def manual_account_key(account_number: str) -> str:
  return f"manual:{account_number}"


class ReconciliationSource(TypedDict):
  type: Literal["psd2", "bank_file", "skatteverket_api", "skatteverket_file", "manual"]
  # ISO timestamp of the last successful sync / import; None when never.
  synced_at: str | None
  # True when the outside truth is older than STALE_AFTER_DAYS.
  stale: bool


type ReconciliationState = Literal["reconciled", "open", "stale", "not_configured"]


class ReconciliationSignoff(TypedDict):
  """The latest active sign-off on an account: "avstämt t.o.m. through_date" with the numbers as they stood."""

  id: str
  account_key: str
  through_date: str
  external_balance: Decimal | None
  ledger_balance: Decimal | None
  unexplained_difference: Decimal | None
  note: str | None
  signed_by: str
  signed_at: str
  reopened_at: str | None
  reopened_by: str | None
  reopen_reason: str | None


class ReconciliationAttachment(TypedDict):
  """One underlag file attached to an account's balansdag (account_reconciliation_attachments)."""

  id: str
  account_key: str
  through_date: str
  file_name: str
  mime_type: str
  size_bytes: int
  sha256: str
  note: str | None
  uploaded_by: str
  uploaded_at: str
  removed_at: str | None
  removed_by: str | None
  removed_reason: str | None


class OpenCounts(TypedDict):
  proposed: int
  unmatched_external: int
  unmatched_ledger: int


class ReconciliationAccountStatus(TypedDict):
  state: ReconciliationState
  # ISO timestamp the status was computed for (snapshot time or now).
  as_of: str
  unexplained_difference: Decimal | None
  open_counts: OpenCounts


class ReconciliationAccount(TypedDict):
  account_key: str
  kind: ReconciliationKind
  account_number: str
  name: str
  currency: str
  logo_url: str | None
  source: ReconciliationSource
  status: ReconciliationAccountStatus | None
  # Another enabled cash account shares this IBAN and currency (reconnect duplicate).
  superseded_by: str | None
  # through_date of the latest active sign-off, None when the account was never signed off.
  signed_off_through: NotRequired[str | None]
  # The outside balance: the bank-reported one of a cash account, Skatteverket's saldo on the skattekonto.
  balance: NotRequired[Decimal | None]
  # ISO timestamp of that balance; None when unknown.
  balance_at: NotRequired[str | None]


class BridgeLine(TypedDict):
  """One explanatory line of the bridge: label + amount + the filter that lists its rows."""

  key: str
  label_sv: str
  label_en: str
  amount: Decimal
  count: int | None
  # Bucket to request from the items endpoint to see these rows, when any.
  items_bucket: str | None


type ReconciliationItemBucket = Literal["proposed", "unmatched_external", "unmatched_ledger", "matched", "ignored", "upcoming", "before_history"]
"""before_history only when asked for by name: rows dated before history_start, outside the bridge and its counts.
Skattekonto: open rows (not linked, not ignored) the 1630 ingående balans carries (crm#1153). Bank: verifikat with no
bank link dated before the first day the bank side covers (crm#1221)."""

RECONCILIATION_ITEM_BUCKETS: tuple[str, ...] = ("proposed", "unmatched_external", "unmatched_ledger", "matched", "ignored", "upcoming", "before_history")

type ReconciliationItemAction = Literal["match", "unmatch", "book", "ignore", "unignore", "review"]

type EntryStatus = Literal["draft", "posted", "reversed"]


class ReconciliationProposalVoucher(TypedDict):
  """One verifikat of a set proposal: its bank leg in the row's direction, positive, in the account currency."""

  journal_entry_id: str
  voucher_number: int | None
  voucher_series: str | None
  entry_date: str
  description: str
  amount: Decimal


class ReconciliationProposal(TypedDict):
  journal_entry_id: str
  voucher_number: int | None
  voucher_series: str | None
  entry_date: str
  description: str
  entry_status: EntryStatus
  confidence: float
  reasons: list[str]
  # An explaining SET of unlinked verifikat whose bank legs sum exactly to the row (#2293): apply with explicit pairs or
  # use_proposals (crm#1668).
  vouchers: NotRequired[list[ReconciliationProposalVoucher]]
  # Skattekonto only: every row id of a group that settles this verifikat together (crm#128); applied as ONE pair.
  external_ids: NotRequired[list[str]]


class LinkedEntry(TypedDict):
  entry_date: str
  voucher_series: str | None
  voucher_number: int | None
  description: str


class SettlementCounterpart(TypedDict):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str | None
  # What it was settled at, debit positive.
  amount: Decimal


class ReconciliationSettlement(TypedDict):
  """A ledger-only settlement a verifikat belongs to: verifikat on the account that take each other out (a wrong
  verifikat and its hand-made rättelse)."""

  # Undo with DELETE .../links/{settlement_id}, or reconcile_unmatch with settlement_id.
  settlement_id: str
  # settled: it holds and the verifikat is listed under matched. broken: another verifikat of it has since been linked
  # to a bank row, makulerat or changed, so this one is unmatched again until the settlement is undone.
  state: Literal["settled", "broken"]
  settled_at: str
  settled_by: str
  counterparts: list[SettlementCounterpart]


class PartiallyLinked(TypedDict):
  # The verifikat's whole net on 1630.
  entry_amount: Decimal
  # Sum of the Skatteverket rows linked to it.
  linked_amount: Decimal
  linked_count: int


class HeldByUncountedRows(TypedDict):
  count: int
  amount: Decimal
  # At most 20 of them.
  external_ids: list[str]


class ReconciliationItem(TypedDict):
  # Qualified id of the row on its side: skattekonto_transaction_id, transaction_id or journal_entry_id.
  item_id: str
  item_type: Literal["skattekonto_transaction", "transaction", "journal_entry"]
  side: Literal["external", "ledger"]
  bucket: ReconciliationItemBucket
  date: str
  description: str
  # Signed amount in the account's natural direction (debit positive on the ledger side), in `currency`.
  amount: Decimal
  # A bank row is in the account's currency. A verifikat on a foreign account is too when its lines state their amount
  # in it; otherwise it is listed in SEK and says so.
  currency: str
  voucher_number: NotRequired[int | None]
  voucher_series: NotRequired[str | None]
  entry_status: NotRequired[EntryStatus]
  linked_journal_entry_id: NotRequired[str | None]
  linked_entry: NotRequired[LinkedEntry | None]
  link_problem: NotRequired[Literal["entry_reversed", "entry_draft", "entry_missing"] | None]
  proposal: NotRequired[ReconciliationProposal | None]
  awaiting_external: NotRequired[bool]
  # Bank ledger rows: the verifikat could be the account's opening balance (booked manually or by import, dated on its
  # fiscal year's first day, no bank link), so "Märk som IB" applies.
  ib_eligible: NotRequired[bool]
  # Skattekonto ledger rows: Skatteverket rows are linked to this verifikat without explaining all of it. `amount` is
  # then what remains: entry_amount - linked_amount, in ledger sign, of either sign.
  partially_linked: NotRequired[PartiallyLinked]
  # Skattekonto ledger rows: Skatteverket rows point at this verifikat without being counted in the comparison yet (an
  # upcoming row booked ahead, or a row dated after the fetched saldo), so `amount` does not subtract them.
  held_by_uncounted_rows: NotRequired[HeldByUncountedRows]
  # Skattekonto outside rows: the event is already in the ledger through verifikat on 1630 that no row is linked to
  # (skattekonto.covered). Link it; booking it would record it a second time.
  covered_by_ledger: NotRequired[bool]
  # Bucket before_history: the row counts in no bridge line.
  before_history: NotRequired[bool]
  # Ledger rows: the settlement the verifikat is part of, when any (bank, and the skattekonto's 1:N links).
  settlement: NotRequired[ReconciliationSettlement | None]
  actions: list[ReconciliationItemAction]


class SkattekontoCovered(TypedDict):
  """Unbooked Skatteverket rows that are already in the ledger through verifikat on 1630 no row is linked to: every open
  row dated on or before through_date. events_equal: those verifikat sum exactly to the rows. ledger_agrees: 1630
  already equals Skatteverket at that date, so what the verifikat hold beyond the rows is the opening difference.
  Booking such a row records it twice: link the rows to the verifikat instead."""

  through_date: str
  kind: Literal["events_equal", "ledger_agrees"]
  event_count: int
  event_total: Decimal
  # The unlinked verifikat on 1630 up to through_date, largest first (at most 10).
  journal_entry_ids: list[str]
  entry_count: int


class SkattekontoStatusBlock(TypedDict):
  saldo_skatteverket: Decimal | None
  # Why the saldo is None: no Skatteverket connection (a saldo fetched before a disconnect is no reading either,
  # crm#1701), or none fetched yet. None when the saldo is known.
  saldo_missing_reason: NotRequired[Literal["not_connected", "not_fetched"] | None]
  fetched_at: str | None
  history_start: str | None
  opening_difference: Decimal | None
  upcoming_count: int
  upcoming_total: Decimal
  ledger_balance_before_start: Decimal | None
  # What the item bucket before_history lists: outside every bridge line and count, and out of Att göra (crm#1153).
  before_history_count: NotRequired[int]
  before_history_total: NotRequired[Decimal]
  covered: NotRequired[SkattekontoCovered | None]


class ManualSpecification(TypedDict):
  """A specification the system keeps for a manual account, in ledger sign (debit positive)."""

  provider: Literal["ar", "ap", "vacation"]
  label_sv: str
  label_en: str
  amount: Decimal
  # Foreign-currency rows left out for lack of a rate (see lib/reports/ar-reconciliation.ts).
  unconverted_fx_count: int


class ManualStatusBlock(TypedDict):
  period_id: str
  period_start: str
  period_end: str
  opening_balance: Decimal
  movement: Decimal
  closing_balance: Decimal
  specification: ManualSpecification | None


# `from` is a Python keyword: the key is spelled through the functional form.
StatusWindowDict = TypedDict("StatusWindowDict", {"from": str | None, "to": str | None})


class StatusCounts(TypedDict):
  proposed: int
  unmatched_external: int
  unmatched_ledger: int
  matched: int
  ignored: int


class ReconciliationStatus(TypedDict):
  account_key: str
  kind: ReconciliationKind
  account_number: str
  currency: str
  window: StatusWindowDict
  as_of: str
  stale: bool
  external_balance: Decimal | None
  ledger_balance: Decimal | None
  difference: Decimal | None
  unexplained_difference: Decimal | None
  is_reconciled: bool
  bridge: list[BridgeLine]
  counts: StatusCounts
  skattekonto: SkattekontoStatusBlock | None
  bank: dict[str, Any] | None
  manual: NotRequired[ManualStatusBlock | None]
  signoff: NotRequired[ReconciliationSignoff | None]


# Outside truth older than this is flagged stale on every read.
STALE_AFTER_DAYS = 7

# A ledger line this close to the snapshot may simply be waiting for Skatteverket to post the same event.
AWAITING_EXTERNAL_DAYS = 5
