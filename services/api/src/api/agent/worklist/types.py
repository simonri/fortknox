"""What the worklist is made of (port of src/lib/worklist/types.ts): its categories, its counts and the rows that name what is due. The one
source of truth for what the user still has to do: every surface that shows a pending-work count reads it from api.agent.worklist.

It imports nothing of the port, so any module may read it. Money is Decimal, except an utlägg total, which is the double the payout sums;
a date is its ISO text.
"""

from decimal import Decimal
from typing import Final, Literal, NotRequired, TypedDict

# Each category says what ends it. The predicates are in api.agent.worklist.categories and api.agent.worklist.due.
type WorklistCategory = Literal[
  "book_transaction",  # An unbooked bank row: is_business IS NULL, not ignored. Never journal_entry_id IS NULL: bulk-booked rows keep it NULL.
  "book_skattekonto",  # A booked skattekonto row on or after the ingående balans without a verifikat. Done: booked or ignored.
  "inbox_document",  # An open inbox item with a document. Done: linked, taken by Arkiv, or its document on a verifikat.
  "suggested_match",  # A match one click confirms. A subset of book_transaction, so never in the total.
  "supplier_invoice_approval",  # An invoice without the attest the company's policy asks for. Done: attested, or no longer payable.
  "verifikat_missing_document",  # A posted verifikat of NEEDS_DOC_SOURCE_TYPES without underlag (BFL 5 kap 7 §). Done: linked or exempted.
  "overdue_invoice",  # Customer invoices past due, less the "Hos inkasso" view's. One thing to do however many.
  "deadline_action",  # A deadline in action_needed or overdue. Done: submitted or confirmed.
  "pending_operations",  # An operation staged by anyone but the system. Done: committed or rejected.
  "suggestion",  # A package switch the system proposes, at most three shown. Done: approved, snoozed, declined or expired.
  "reconciliation_due",  # An account not signed off through last month, for companies that sign off. Done: a later sign-off.
  "expense_payout",  # A person owed for utlägg, not a receipt: one transfer each. Done: paid out, on a salary run, or deleted.
  "skattekonto_payment_due",  # The next charge the saldo does not cover. Done: the saldo covers it, or its date passes.
  "document_relevance",  # A document held at Arkiv's door. Done: admitted or removed.
  "document_unclassified",  # A document the classifier could not type. Done: a person picked the type.
  "document_field_review",  # A document whose two readings disagree on a field. Done: every field settled.
  "agreement_payment_missed",  # A payment an agreement says was due and the bank never showed. Done: matched or waived.
  "arkiv_finding",  # A finding of the nightly lint. Done: applied, dismissed, or no longer found.
  "peppol_delivery_failed",  # An issued invoice whose newest Peppol delivery failed. Done: a newer delivery, or the invoice is paid.
  "collection_decision",  # A collection case that waits for the company's decision. Done: the stage moves on.
  "collection_attention",  # A collection case a person must look at. Done: each source row leaves its state.
  "collection_settlements_to_book",  # A payout from the collections provider. Done: booked or ignored.
  "collected_payments_to_book",  # A payment a debtor made to the collections provider. Done: booked.
  "collection_batch_ready",  # The invoices of the day's collections batch, not in pending_operations. Done: approved or rejected.
  "reminder_batch_ready",  # The invoices of the day's reminder batch, not in pending_operations. Done: approved, rejected or withdrawn.
  "bank_switch",  # An Enable Banking connection to switch before the campaign's deadline. Done: switched or removed.
  "payments_verification_renewal",  # The payments verification to start or renew. Done: the provider answers valid.
  "supplier_payee_change",  # An invoice whose stated bank details nobody decided on. Done: confirmed, rejected or paid.
  "documents_to_sign",  # A document waiting for this user's BankID signature. Done: signed, declined, cancelled or expired.
  "payment_failed",  # An invoice whose newest bank payment was rejected or failed. Done: a new attempt, or the invoice is settled.
  "attested_to_pay",  # Supplier invoices to pay, less the payment_failed rows. One thing to do however many.
  "payments_to_sign",  # Bank payments nobody has signed. One thing to do however many.
]

WORKLIST_CATEGORIES: Final[tuple[WorklistCategory, ...]] = WorklistCategory.__value__.__args__


class PaymentFailedDue(TypedDict):
  """A supplier invoice whose bank payment did not go through ("Betalningen till {mottagare} gick inte igenom")."""

  payment_order_id: str
  supplier_invoice_id: str
  payee_name: str
  supplier_invoice_number: str | None
  arrival_number: int | None
  due_date: str | None
  amount: Decimal
  currency: str
  status: Literal["rejected", "failed"]
  reason_code: str | None
  """The bank's reason code; None when it gave none."""
  ended_at: str | None
  """When the bank answered; None when unknown."""


class SupplierPayeeChangeDue(TypedDict):
  """A supplier invoice whose stated bank details wait for a person ("Nya bankuppgifter hos {leverantör}")."""

  supplier_invoice_id: str
  supplier_id: str
  supplier_name: str
  supplier_invoice_number: str | None
  arrival_number: int | None
  due_date: str
  alert: Literal["changed", "new_supplier_account"]
  """changed: the card has other accounts; new_supplier_account: the card has none, for a supplier paid before."""
  decision: Literal["confirmed", "rejected"] | None
  """None while nobody decided; rejected keeps the payment held (and the row gone)."""
  hold: Literal["payee_unconfirmed", "payee_rejected"] | None
  old_payee: str | None
  """The account the supplier card pays today, as a label; None for an empty card."""
  new_payee: str
  """The account the invoice states, as a label."""


class DocumentToSignDue(TypedDict):
  """A document waiting for the signed-in user's BankID signature ("Signera {rubrik}", /signering/<signer_id>)."""

  signer_id: str
  signing_request_id: str
  title: str
  role_label: str | None
  """The signer's role on the request ("Styrelseledamot"), when the sender gave one."""
  expires_at: str


class PaymentsVerificationDue(TypedDict):
  """The payments verification to start ("Verifiera företaget för betalningar via banken") or to renew."""

  state: Literal["not_started", "expiring", "expired"]
  valid_until: str | None
  """The date the provider holds the verification valid through; None when it never said."""
  days_left: int | None
  """Whole days left; 0 on the day, negative after."""


class BankSwitchDue(TypedDict):
  """An Enable Banking connection the switch campaign waits for ("Byt bankkopplingen för {bank} senast {date}")."""

  connection_id: str
  bank_name: str
  deadline: str
  days_left: int
  """Whole days left; 0 on the day, negative after."""
  passed: bool
  urgent: bool
  """Inside 14 days of the deadline, or past it: the row moves to the top."""


class ExpensePayoutDue(TypedDict):
  """A person the company owes for registered, unpaid utlägg ("Betala ut utlägg till {name}")."""

  key: str
  """employee_id, or `owner:<claimant_name trimmed and lower-cased>` for claims without one."""
  employee_id: str | None
  claimant_name: str
  liability_account: str
  """2893 (AB owner), 2018 (EF owner) or 2820 (employee)."""
  claim_count: int
  claim_ids: list[str]
  """The registered claims behind the total, in expense_date order."""
  total_sek: float
  oldest_expense_date: str


class SupplierInvoiceAttestDue(TypedDict):
  """A supplier invoice waiting for the signed-in user's attest ("Attestera {leverantör} {belopp}"). One person's view of
  supplier_invoice_approval, so it is not added to the total."""

  supplier_invoice_id: str
  supplier_name: str | None
  supplier_invoice_number: str | None
  arrival_number: int
  total: Decimal
  currency: str
  due_date: str


class AttestedToPayDue(TypedDict):
  """The supplier invoices waiting to be paid ("Betala N leverantörsfakturor")."""

  count: int
  next_due: str
  """The earliest due date among them."""
  overdue: int
  """How many have passed their due date."""


class PaymentsToSignDue(TypedDict):
  """The bank payments that wait for a person's approval or BankID signature ("Signera N betalningar")."""

  count: int
  to_approve: int
  """How many of them nobody has approved yet; the rest wait only for the BankID."""
  next_date: str
  """The earliest day the bank is asked to pay one of them."""
  amount: Decimal | None
  """What they add up to when they share one currency; None across currencies."""
  currency: str | None


class SkattekontoPaymentDue(TypedDict):
  """The next charge Skatteverket will draw that the skattekonto balance does not cover ("Betala in till Skatteverket")."""

  due: str
  charge: Decimal
  """Everything Skatteverket draws on `due`, as a positive amount."""
  balance: Decimal | None
  """The last synced saldo; None without a balance snapshot."""
  amount: Decimal
  """What has to be paid in, always above 0: charge minus balance (the whole charge when the balance is unknown), less what bank
  payments to the skattekonto already cover."""
  count: int
  """Number of skattekonto rows drawn on `due`."""
  ocr: str | None
  """None when the company's org number cannot produce one."""
  bankgiro: str


class OverdueInvoicesDue(TypedDict):
  """A company's overdue customer invoices as one row ("N kundfakturor har förfallit"), never one per invoice."""

  count: int
  remaining_sek: Decimal
  """What the customers still owe: remaining_amount for a SEK invoice, the same share of total_sek for one in another currency."""
  unconverted_count: int
  """Invoices in another currency with no SEK amount stored: counted, not summed."""
  oldest_due_date: str
  oldest_days_overdue: int
  """The day after the due date is day 1."""


class ToBook(TypedDict):
  bankRows: int
  foundPairs: int


class WorklistCounts(TypedDict):
  counts: dict[WorklistCategory, int]
  total: int
  """Distinct things to do: without suggested_match, and a grouped row counts as one."""
  overdueInvoices: NotRequired[OverdueInvoicesDue | None]
  """The grouped overdue row's facts, so the row and its count never disagree after a refetch."""
  inboxHref: NotRequired[str]
  """Where the inbox lives for this company."""
  toBook: NotRequired[ToBook]
  """Att bokföra's own figures, where the booking screen is switched on: every open bank row and the receipts shown on theirs."""
  incomplete: NotRequired[bool]
  """True when a count could not be read and answered zero: a zero total then does not mean nothing waits."""


class CustomerInvoiceAllocation(TypedDict):
  kind: Literal["customer_invoice"]
  invoice_id: str
  amount: Decimal


class SupplierInvoiceAllocation(TypedDict):
  kind: Literal["supplier_invoice"]
  supplier_invoice_id: str
  amount: Decimal


type InvoiceSetAllocation = CustomerInvoiceAllocation | SupplierInvoiceAllocation
"""One allocation of a several-invoice suggestion, in the shape the batch allocation dialog takes."""


class SuggestedMatch(TypedDict):
  """A transaction and what it pays, ready for one click. `kind` picks the endpoint that confirms it."""

  transaction_id: str
  transaction_date: str
  transaction_description: str
  transaction_amount: Decimal
  transaction_currency: str
  kind: Literal["invoice", "supplier_invoice", "rot_rut_payout", "expense_payout"]
  candidate_id: str
  """The invoice, the begäran or the person's key; the first of them for a set, whose numbers candidate_number joins."""
  candidate_number: str | None
  counterparty_name: str | None
  candidate_total: Decimal | float | None
  request_ids: NotRequired[list[str]]
  """rot_rut_payout: every begäran a bundled transfer settles. Absent for a stored hint."""
  claim_ids: NotRequired[list[str]]
  """expense_payout: the registered claims the transfer pays."""
  allocations: NotRequired[list[InvoiceSetAllocation]]
  """invoice and supplier_invoice: the several invoices the row settles, each at what it still owes. Confirmed in the batch
  allocation, never in one click. Absent for a single invoice."""


NEEDS_DOC_SOURCE_TYPES: Final[tuple[str, ...]] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "webshop_order",
  "pos_daily_sales",
  "inbox_item",
)
"""The journal entry source types that require underlag (BFL 5 kap 7 §); system-generated ones (VAT settlement, year-end, revaluation)
are exempt by omission. The single source of truth for every surface that asks."""
