"""Port of Accounted's shared types (src/types/index.ts, imported there as `@/types`).

Every export of the TS file has a counterpart here under the same name:

- A string union is a PEP 695 `type X = Literal[...]` alias. A union derived from a const tuple (`(typeof X)[number]`)
  is spelled once as the Literal, and the tuple is derived from it with `get_args`, in the TS order.
- An interface, or an object type alias, is a `TypedDict`: these are the JSON and row shapes the TS passes around,
  not validators (request validation lives in api.common.api_schemas). `?` is `NotRequired`, `| null` is `| None`,
  `extends` is TypedDict inheritance, an inline object type is a TypedDict named <Owner><Field> declared just above
  its owner, and `Partial<Record<K, V>>` / `Record<K, V>` are `dict[K, V]`. A field named after a Python keyword
  (`class`) uses the functional TypedDict syntax.
- TS `number` is `Decimal` (money, rates, quantities, scores; Numeric in the DB) or `int` where the value is a count,
  an ordinal, a day/month/year number or an Integer column; never `float`, except the assistant panel's pixel
  geometry (AgentPanelFloatRect, AgentPanelState.dock_width).
- The six runtime values (COMPANY_MIGRATION_RESET_COUNT_KEYS, CURRENCIES, FOREIGN_CURRENCIES, INVOICE_QR_MODES,
  TRANSACTION_METHODS, VAT_RUTA_LABELS) are pinned to the TS by tests/parity/platform/test_parity_shared_types.py,
  which also pins every union's values and every object type's keys against the TS compiler's view of the file.

Types the TS imports from other modules' files (`import('@/lib/...')`) come from their owner packages. A forward
reference is quoted, since a TypedDict body is evaluated when the class is created.
"""

import importlib
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict, get_args

from api.agent.risk_tiers import PendingOperationType as PendingOperationType
from api.documents.intake_sources import IntakeSourceId
from api.invoices.delivery_address import InvoiceDeliveryAddress
from api.reports.class_8_groups import Class8GroupKey
from api.salary.vacation_liability_method import VacationLiabilityMethod
from api.vat.service import AccountVatBox, AccountVatTreatment

# api.invoices.service imports this module (through api.invoices.payment_accounts), so its override vocabulary is
# looked up when the alias is first evaluated, after both modules have loaded.
type InvoiceVatTreatmentOverride = importlib.import_module("api.invoices.service").InvoiceVatTreatmentOverride

# Entity types (legal forms). Every form-dependent fact lives in one profile
# per form under lib/company/forms/ (docs/LEGAL-FORMS.md); call sites read a
# capability through lib/company/entity-type.ts and never compare the form to
# a string. Adding a member here fails compilation until the profile exists.
type EntityType = Literal["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]


# Swedish accounting framework. K2 (BFNAR 2016:10) is the default simplified
# ruleset for smaller AB; K3 (BFNAR 2012:1) is the principles-based ruleset
# required for medium-to-large AB and permitted voluntarily for smaller ones.
# Only meaningful for legal forms that prepare an annual report. Eligibility
# for a specific framework is resolved through lib/company/entity-type.ts.
type AccountingFramework = Literal["k2", "k3"]


# The country whose law a company's books follow (ISO 3166-1 alpha-2) and the
# currency its ledger is kept in (ISO 4217). Pinned by CHECKs on companies
# (migration 20261016006000) to the one country and currency the product
# supports; a country pack widens the CHECK and these types together.
type CompanyJurisdiction = Literal["SE"]
type LedgerCurrency = Literal["SEK"]


# Company role for multi-tenant access. 'invoicer' (shown as Fakturering)
# reaches only customers, invoices, quotes, orders and articles
# (lib/auth/invoicer).
type CompanyRole = Literal["owner", "admin", "member", "viewer", "invoicer"]


# Team (consulting firm grouping). 'personal' teams are the implicit
# one-per-user grouping; 'byra' teams are ops-created accounting-firm
# tenants (WL-08) with invites, a brand, and cockpit access.
class Team(TypedDict):
  id: str
  name: str
  kind: Literal["personal", "byra"]
  created_by: str
  created_at: str
  updated_at: str


# Company (multi-tenant identity)
class Company(TypedDict):
  id: str
  name: str
  org_number: str | None
  entity_type: EntityType
  accounting_framework: AccountingFramework
  jurisdiction: CompanyJurisdiction
  ledger_currency: LedgerCurrency
  created_by: str
  team_id: str | None
  archived_at: str | None
  created_at: str
  updated_at: str
  # Denormalised from company_settings onto the active company in the
  # dashboard layout so context consumers (e.g. the settings rail) can tell
  # whether the company is a registered employer without an extra fetch.
  # Optional because it isn't a column on `companies`. #782
  pays_salaries: NotRequired[bool]


type CompanyMigrationResetCountKey = Literal[
  "journal_entries",
  "journal_entry_lines",
  "committed_import_entries",
  "transactions",
  "fiscal_periods",
  "documents",
  "voucher_sequences",
  "sie_imports",
  "bank_file_imports",
  "skattekonto_file_imports",
  "customers",
  "suppliers",
  "invoices",
  "supplier_invoices",
  "bank_connections",
]
COMPANY_MIGRATION_RESET_COUNT_KEYS: tuple[CompanyMigrationResetCountKey, ...] = get_args(CompanyMigrationResetCountKey.__value__)


type CompanyMigrationResetBlockerCode = Literal[
  "company_not_found",
  "company_already_archived",
  "migration_window_expired",
  "sandbox_company",
  "locked_or_closed_periods",
  "authority_submission_detected",
  "live_bank_connections",
  "imports_in_progress",
  "active_integrations_or_schedules",
  "background_work_in_progress",
]


class CompanyMigrationResetBlocker(TypedDict):
  code: CompanyMigrationResetBlockerCode
  count: int


class CompanyMigrationResetEligibility(TypedDict):
  eligible: bool
  display_name: str
  created_at: str
  window_ends_at: str
  counts: dict[CompanyMigrationResetCountKey, int]
  blockers: list[CompanyMigrationResetBlocker]


class CompanyMigrationResetRpcResult(TypedDict):
  ok: bool
  code: NotRequired[str]
  details: NotRequired[Any]
  eligibility: NotRequired[CompanyMigrationResetEligibility]
  reset_id: NotRequired[str]
  source_company_id: NotRequired[str]
  replacement_company_id: NotRequired[str]
  archived_at: NotRequired[str]
  counts: NotRequired[dict[CompanyMigrationResetCountKey, int]]


# Fiscal-year reset (issue #1883): guarded hard-delete of one OPEN fiscal
# year's vouchers. Mirrors the migration-reset envelope shapes above.
type FiscalYearResetBlockerCode = Literal[
  "period_closed",
  "period_locked",
  "company_lock_date",
  "year_end_state",
  "arsredovisning_state",
  "next_year_dependency",
  "vat_declared",
  "agi_declared",
  "rot_rut_state",
  "cross_year_reference",
  "retained_import_history",
  "unfinished_import",
  "sie_import_in_place",
]


class FiscalYearResetBlocker(TypedDict):
  code: FiscalYearResetBlockerCode
  count: NotRequired[int]
  date: NotRequired[str]


class FiscalYearResetEligibilityPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str


class FiscalYearResetEligibilityCounts(TypedDict):
  vouchers: int
  documents_to_detach: int


class FiscalYearResetEligibilityNextPeriod(TypedDict):
  id: str
  name: str
  has_opening_balances: bool


class FiscalYearResetEligibility(TypedDict):
  eligible: bool
  blockers: list[FiscalYearResetBlocker]
  period: FiscalYearResetEligibilityPeriod
  counts: FiscalYearResetEligibilityCounts
  # The following räkenskapsår, when one exists. Its own opening balances
  # are never touched by the reset and are disclosed, not treated as a
  # dependency (migration 20260904163000).
  next_period: FiscalYearResetEligibilityNextPeriod | None


class FiscalYearResetRpcResult(TypedDict):
  ok: bool
  code: NotRequired[str]
  eligible: NotRequired[bool]
  blockers: NotRequired[list[FiscalYearResetBlocker]]
  period: NotRequired[FiscalYearResetEligibilityPeriod]
  counts: NotRequired[FiscalYearResetEligibilityCounts]
  next_period: NotRequired[FiscalYearResetEligibilityNextPeriod | None]
  deleted: NotRequired[int]
  detached_documents: NotRequired[int]
  period_name: NotRequired[str]


# Owner reopen of a year closed with a bokslut in Accounted (crm#1290;
# migration 20261018120000, lib/core/bookkeeping/fiscal-year-reopen.ts).
# form_not_supported is the app's own gate (a form without an årsredovisning);
# every other code comes from fiscal_year_reopen_snapshot.
type FiscalYearReopenBlockerCode = Literal[
  "not_closed_with_bokslut",
  "closed_externally",
  "annual_report_submitted",
  "annual_report_signed",
  "later_year_closed",
  "next_year_locked",
  "company_lock_date",
  "registry_unavailable",
  "annual_report_registered",
  "form_not_supported",
]


class FiscalYearReopenBlocker(TypedDict):
  code: FiscalYearReopenBlockerCode
  # company_lock_date: the lock date.
  date: NotRequired[str]
  # next_year_locked: the next year's name.
  name: NotRequired[str]


# A verifikat the reopen reverses by storno, in the order it does so.
class FiscalYearReopenEntry(TypedDict):
  id: str
  kind: Literal["result_appropriation", "opening_balance", "closing_entry", "currency_revaluation"]
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  fiscal_period_id: str


class FiscalYearReopenEligibilityPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str
  closing_entry_id: str | None


class FiscalYearReopenEligibilityNextPeriod(TypedDict):
  id: str
  name: str


class FiscalYearReopenEligibilityAnnualReport(TypedDict):
  versions_to_supersede: int
  pending_signatures: int
  agm_date: str | None


class FiscalYearReopenEligibilityRegistry(TypedDict):
  fetched_at: str | None
  reports: int | None


class FiscalYearReopenEligibility(TypedDict):
  eligible: bool
  blockers: list[FiscalYearReopenBlocker]
  # A reopen that stopped midway: the year is open, its bokslut not yet reversed.
  resume: bool
  period: FiscalYearReopenEligibilityPeriod
  next_period: FiscalYearReopenEligibilityNextPeriod | None
  entries: list[FiscalYearReopenEntry]
  annual_report: FiscalYearReopenEligibilityAnnualReport
  registry: FiscalYearReopenEligibilityRegistry


# `extends Partial<FiscalYearReopenEligibility>`: every eligibility key is optional here.
class FiscalYearReopenRpcResult(TypedDict):
  eligible: NotRequired[bool]
  blockers: NotRequired[list[FiscalYearReopenBlocker]]
  resume: NotRequired[bool]
  period: NotRequired[FiscalYearReopenEligibilityPeriod]
  next_period: NotRequired[FiscalYearReopenEligibilityNextPeriod | None]
  entries: NotRequired[list[FiscalYearReopenEntry]]
  annual_report: NotRequired[FiscalYearReopenEligibilityAnnualReport]
  registry: NotRequired[FiscalYearReopenEligibilityRegistry]
  ok: bool
  code: NotRequired[str]
  period_name: NotRequired[str]
  resumed: NotRequired[bool]
  closing_entry_id: NotRequired[str | None]
  next_period_id: NotRequired[str | None]
  superseded_version_ids: NotRequired[list[str]]
  voided_signature_request_ids: NotRequired[list[str]]


class UserUiStateTxColumns(TypedDict):
  hidden: NotRequired[list[str]]


# Shape of user_preferences.ui_state. All fields optional: the bag grows
# as UI surfaces add preferences (UI migration plan PR 2/3). Stored bags may
# still carry retired keys (shell, nav_collapsed, nav_folds) from the old
# Standard layout; nothing reads them.
class UserUiState(TypedDict):
  # Split-button last-used create modes, keyed per surface (plan PR 3/4),
  # e.g. create_mode.bookkeeping = 'mall'.
  create_mode: NotRequired[dict[str, str]]
  # Assistant panel geometry (components/agent/AgentSheet): docked width,
  # undocked floating rect, and which of the two modes is active. Client
  # re-clamps to the current viewport on read, so stale sizes from another
  # screen are safe.
  agent_panel: NotRequired["AgentPanelState"]
  # One-time expired-trial dialog acknowledgement, keyed per company
  # (companyId -> ISO timestamp of the ack). Lives on the user so each
  # member of a company sees the notice once.
  trial_expired_ack: NotRequired[dict[str, str]]
  # Transaktioner column visibility (lib/transactions/columns-v2).
  tx_columns: NotRequired[UserUiStateTxColumns]
  # Kom igång steps this user chose to skip, keyed per company
  # (companyId -> step ids, lib/onboarding/checklist SKIPPABLE_SETUP_STEPS).
  setup_skipped: NotRequired[dict[str, list[str]]]
  # Hem's first-thing block closed by this user, keyed per company
  # (companyId -> ISO timestamp of the close, lib/onboarding/first-thing).
  first_thing_closed: NotRequired[dict[str, str]]
  # When this user last went through Hem's question walk, keyed per company
  # (companyId -> ISO timestamp); only questions filed later are walked again.
  hem_questions_passed: NotRequired[dict[str, str]]
  # One-time Discord invite card (components/community/DiscordInviteCard):
  # ISO timestamp of when the user closed it or clicked through. Per user,
  # not per company: it is one community.
  discord_invite_dismissed_at: NotRequired[str]
  # The floating support button (components/support/SupportAskTrigger)
  # hidden by this person, with its X or under Inställningar > Ditt konto.
  # Its own choice: hide_assistant_fab is the built-in assistant's button.
  support_fab_hidden: NotRequired[bool]
  # Favoriter (lib/navigation/favorites): the hrefs of the menu rows this
  # person pinned, in the order they were added. Per person, not per company:
  # the sidebar draws only the ones the open company's menu shows.
  nav_favorites: NotRequired[list[str]]
  # Row density of the verifikat list (components/bookkeeping/
  # JournalEntryList). Per person, for every company and device: a sign-out
  # empties the browser's storage, so it is kept here.
  journal_density: NotRequired[Literal["compact", "comfortable"]]
  # Startsida, keyed per company (companyId -> start page id,
  # lib/company/start-page.ts): where a sign-in or a company switch lands
  # when nothing asked for another page. Read through storedStartPages: an
  # id this build does not know reads as no choice.
  start_page: NotRequired[dict[str, str]]


type AgentPanelMode = Literal["docked", "floating"]


# Viewport pixels of the undocked assistant window.
class AgentPanelFloatRect(TypedDict):
  x: float
  y: float
  w: float
  h: float


class AgentPanelState(TypedDict):
  mode: NotRequired[AgentPanelMode]
  dock_width: NotRequired[float]
  float: NotRequired[AgentPanelFloatRect]


# Transaction categories
type TransactionCategory = Literal[
  "income_services",
  "income_products",
  "income_other",
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_office",
  "expense_marketing",
  "expense_professional_services",
  "expense_education",
  "expense_representation",
  "expense_consumables",
  "expense_vehicle",
  "expense_telecom",
  "expense_bank_fees",
  "expense_card_fees",
  "expense_currency_exchange",
  "expense_other",
  "private",
  "uncategorized",
]


# Customer types for VAT handling
type CustomerType = Literal[
  "individual",  # Swedish private person
  "swedish_business",  # Swedish company
  "eu_business",  # EU company (needs VAT validation)
  "non_eu_business",  # Non-EU company
]


# Invoice status
# 'written_off': a konstaterad kundförlust removed the claim from 1510
# (lib/customer-loss). Entered and left only through record_invoice_write_off.
type InvoiceStatus = Literal["draft", "sent", "paid", "partially_paid", "overdue", "cancelled", "credited", "written_off"]


# Invoice document type
type InvoiceDocumentType = Literal["invoice", "proforma", "delivery_note", "quote"]


# Offert decision. Lives in invoices.quote_status for document_type 'quote'
# only; the lifecycle column `status` keeps meaning draft / sent / cancelled.
# "expired" is never stored: derive it with isQuoteExpired() (lib/invoices/quote-status.ts).
type QuoteStatus = Literal["open", "accepted", "declined"]


# Supplier types
type SupplierType = Literal["swedish_business", "eu_business", "non_eu_business"]


# Supplier invoice status
# 'reversed' marks a credit note whose journal entry was storno-reversed via
# "Ångra kreditering". The row is preserved (BFL 7 kap) rather than hard-deleted.
type SupplierInvoiceStatus = Literal["registered", "approved", "paid", "partially_paid", "overdue", "disputed", "credited", "reversed"]


# What an EU supplier's reverse-charge invoice bought: goods (ruta 20) or
# services (ruta 21). supplier_invoices.reverse_charge_kind; NULL = services.
type SupplierInvoiceReverseChargeKind = Literal["eu_goods", "eu_services"]
SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS: tuple[SupplierInvoiceReverseChargeKind, ...] = get_args(SupplierInvoiceReverseChargeKind.__value__)


# VAT treatment
type VatTreatment = Literal[
  "standard_25",  # 25% Swedish VAT
  "reduced_12",  # 12% reduced rate
  "reduced_6",  # 6% reduced rate
  "reverse_charge",  # EU reverse charge (0%)
  "reverse_charge_domestic",  # Domestic reverse charge, construction services (0%, ruta 41)
  "export",  # Non-EU export (0%)
  "exempt",  # VAT exempt
  "outside_scope",  # No Swedish VAT: not a supply made in Sweden (dröjsmålsränta on a räntefaktura, no ruta)
]


# The moms a learned counterparty template stores: a treatment, or 'unknown'
# for moms its bookings carried that is no one Swedish rate of the net (a
# mixed invoice). Such a template books no moms of its own and is never
# booked without a review (lib/bookkeeping/counterparty-templates.ts).
type TemplateVatTreatment = VatTreatment | Literal["unknown"]


# Accounting method (bokföringsmetod)
type AccountingMethod = Literal["accrual", "cash"]


# Moms reporting period
type MomsPeriod = Literal["monthly", "quarterly", "yearly"]


type TaxFilingMethod = Literal["electronic", "paper"]


# Reconciliation method
type ReconciliationMethod = Literal["auto_exact", "auto_date_range", "auto_reference", "auto_fuzzy", "manual"]


# Processing history (behandlingshistorik): event-driven audit trail per BFNAR 2013:2 kap 8
# Who an event in processing_history names (the actor JSONB's `type`).
# 'service_account': a service account's key (lib/service-accounts), with the
# key's id and the account's name as the label, where a person's key records
# 'api_key'. Kept in step with heal_cash_account_twins, the one SQL function
# that checks the list (migration 20261016130000).
type ProcessingHistoryActorType = Literal["user", "system", "llm", "cron", "api_key", "service_account"]


class ProcessingHistoryActor(TypedDict):
  type: ProcessingHistoryActorType
  id: str
  label: NotRequired[str]


type ProcessingHistoryAggregateType = Literal[
  "Document", "BankTransaction", "MatchProposal", "Verifikation", "CounterpartyTemplate", "Period", "Migration", "System", "Invoice", "SupplierInvoice"
]


# Bank connection status
# 'pending_selection' = PSD2 consent granted, awaiting user to pick which
# accounts to actually sync. No transactions are pulled in this state.
type BankConnectionStatus = Literal["pending", "pending_selection", "active", "expired", "revoked", "error"]


# Currency types
#
# Currencies the app can book. Single source for every TS list: the Zod
# schema, the form dropdowns and the MCP tool schemas all derive from this
# tuple. Must match the seed of public.currencies (supabase/migrations), and
# every foreign member needs a rate source in RIKSBANKEN_CURRENCIES
# (lib/currency/riksbanken.ts), which is the wider set a rate exists for;
# lib/currency/__tests__/currencies.test.ts pins both.
type Currency = Literal["SEK", "EUR", "USD", "GBP", "NOK", "DKK", "CHF", "CAD"]
CURRENCIES: tuple[Currency, ...] = get_args(Currency.__value__)


# Currencies that need an exchange rate to reach SEK.
FOREIGN_CURRENCIES: tuple[Currency, ...] = tuple(c for c in CURRENCIES if c != "SEK")


# The one payment QR code an invoice PDF prints (migration 20261004004343).
# company_settings.invoice_qr_mode is the company default; invoices.qr_mode
# overrides it per invoice (null inherits). auto = Swish to a private
# customer when usable, else the bank-app QR, else Swish, else the payment
# link; an explicit mode that cannot be printed prints none
# (lib/invoices/payment-qr.ts says why). Must match the CHECK constraints.
type InvoiceQrMode = Literal["auto", "bank_app", "swish", "payment_link", "none"]
INVOICE_QR_MODES: tuple[InvoiceQrMode, ...] = get_args(InvoiceQrMode.__value__)


class InvoicePaymentAccount(TypedDict):
  bank_name: str | None
  clearing_number: str | None
  account_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  swish: str | None
  iban: str | None
  bic: str | None
  # Foreign non-IBAN routing: ABA routing number (USD), sort code (GBP),
  # BSB (AUD) or a comparable national bank code. Only meaningful together
  # with foreign_account_number + bic on a non-SEK account.
  bank_code: NotRequired[str | None]
  # Foreign account number for non-IBAN countries (US/UK/AU/CA style).
  foreign_account_number: NotRequired[str | None]


# Editable invoice email texts (standard invoices only; sv + en).
# Missing / whitespace-only fields fall back to the hardcoded defaults in
# lib/email/invoice-templates.ts. Supports the fixed placeholder set
# {fakturanummer} {kundnamn} {förnamn} {företag} {förfallodatum} {belopp}.
class InvoiceEmailTextOverrides(TypedDict):
  subject: NotRequired[str]
  greeting: NotRequired[str]
  body: NotRequired[str]
  signoff: NotRequired[str]


class InvoiceEmailTexts(TypedDict):
  sv: NotRequired[InvoiceEmailTextOverrides]
  en: NotRequired[InvoiceEmailTextOverrides]


# Editable reminder email texts per reminder level (Swedish only), stored in
# company_settings.reminder_text_overrides. The sender that read them was
# removed in Plan 2 step 18; the column and its settings schema remain.
# Supports the fixed placeholder set {fakturanummer} {kundnamn} {förnamn}
# {företag} {fakturadatum} {förfallodatum} {belopp} {dagar}. TEXT only:
# reminder fee and interest math are unaffected (Lag 1981:739 caps the
# påminnelseavgift at 60 kr; the 450 kr förseningsersättning is out of scope).
class ReminderTextOverride(TypedDict):
  subject: NotRequired[str]
  body: NotRequired[str]


class ReminderTextOverrides(TypedDict):
  level_1: NotRequired[ReminderTextOverride]
  level_2: NotRequired[ReminderTextOverride]
  level_3: NotRequired[ReminderTextOverride]


type InvoiceFontFamily = Literal["Helvetica", "Times-Roman", "Courier", "Source Sans 3", "Source Serif 4", "Custom"]


# Company Settings
class CompanySettings(TypedDict):
  id: str
  user_id: str
  company_id: str
  # Entity info
  entity_type: EntityType
  company_name: str | None
  org_number: str | None
  # Address
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  country: str
  # Säte: the municipality the company is registered in (SCB Säteskommun
  # at creation). Printed as säte in the annual report; not the postal
  # town, which is `city`. Null until known.
  registered_office: NotRequired[str | None]
  # Contact
  phone: str | None
  email: str | None
  website: str | None
  # Tax registration
  pays_salaries: bool
  # null = never attested; deadline generation falls back to pays_salaries.
  employer_registered: NotRequired[bool | None]
  employer_seasonal: NotRequired[bool]
  f_skatt: bool
  vat_registered: bool
  vat_number: str | None
  moms_period: MomsPeriod | None
  periodisk_sammanstallning_period: Literal["monthly", "quarterly"]
  vat_taxable_base_over_40m: bool
  vat_has_eu_trade: bool
  vat_filing_method: TaxFilingMethod
  periodisk_sammanstallning_enabled: bool
  periodisk_sammanstallning_filing_method: TaxFilingMethod
  # Annual kontrolluppgifter (KU10/KU20/KU31) reminder, due 31 January.
  kontrolluppgifter_enabled: bool
  # Begäran om utbetalning reminder (ROT/RUT and grön teknik), due 31
  # January after the payment year (Lag 2009:194 8 § for ROT/RUT; the same
  # 31 January rule for grön teknik per Skatteverket). Rows are only
  # generated for years that actually have paid deduction invoices. The
  # column name is kept for wire stability.
  rot_rut_enabled: bool
  # Long-tail deadlines, explicit opt-in only ("Fler deadlines" in tax
  # settings). OSS/IOSS are EU-law deadlines that never move to the next
  # banking day.
  oss_enabled: bool
  ioss_enabled: bool
  intrastat_enabled: bool
  punktskatt_enabled: bool
  fyllnadsinbetalning_enabled: bool
  # Tax contact (SKV-filings, periodisk sammanställning, AGI, etc.)
  tax_contact_name: str | None
  tax_contact_phone: str | None
  tax_contact_email: str | None
  # Fiscal year
  fiscal_year_start_month: int  # 1-12
  # Transient first-year fields (used during onboarding, not persisted in DB)
  is_first_fiscal_year: NotRequired[bool]
  first_year_start: NotRequired[str]
  first_year_end: NotRequired[str]
  # Preliminary tax
  preliminary_tax_monthly: Decimal | None
  # First förfallodag of the debiterad preliminärskatt per Skatteverket's
  # decision (YYYY-MM-DD). No F-skatt payment deadline is generated for a
  # month before it. Null: none.
  preliminary_tax_first_due_date: NotRequired[str | None]
  # Share capital per Bolagsverket (aktiekapital note in the annual report).
  # Kvotvärde is derived as aktiekapital / antal_aktier, never stored.
  aktiekapital: NotRequired[Decimal | None]
  antal_aktier: NotRequired[int | None]
  # Bank details for invoices
  bank_name: str | None
  clearing_number: str | None
  account_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  swish: str | None
  iban: str | None
  bic: str | None
  # Swedbank's own ids for pain.001 files (MIG 2.0): the SignerID goes in
  # InitgPty, the Corporate Pay agreement id in Dbtr/Id. Read only when the
  # company's bank resolves to Swedbank (lib/payments/swedbank.ts).
  swedbank_signer_id: NotRequired[str | None]
  swedbank_corporate_pay_id: NotRequired[str | None]
  # Nordea's Signer ID for pain.001 files: InitgPty with SchmeNm CUST. Read
  # only when the company's bank resolves to Nordea (lib/payments/nordea.ts).
  nordea_signer_id: NotRequired[str | None]
  # Nordea's CCM agreement id for pain.001 files: Dbtr with SchmeNm BANK.
  # Read only when the company's bank resolves to Nordea.
  nordea_agreement_id: NotRequired[str | None]
  # Foreign non-IBAN routing, only ever populated on the render-time copy
  # produced by companyWithInvoicePaymentAccount (never a DB column).
  bank_code: NotRequired[str | None]
  foreign_account_number: NotRequired[str | None]
  # Invoice payment instructions keyed by the currency they can receive.
  # Legacy bank fields above remain the SEK fallback for older companies.
  invoice_payment_accounts: NotRequired[dict[Currency, InvoicePaymentAccount]]
  # Accounting method
  # Capitalise finansiella leasingavtal (K3 20.5) instead of the 20.29 relief (default off).
  finance_lease_capitalisation: NotRequired[bool]
  accounting_method: AccountingMethod
  # #967: when true (accrual only), registering supplier invoices / sending
  # customer invoices does NOT book them; booking is a separate explicit step.
  defer_invoice_booking: NotRequired[bool]
  # Revalue open foreign-currency items at each month end, reversed the next day (default off).
  fx_revaluation_monthly: NotRequired[bool]
  # One click on a bank row's suggestion books it without a review when the
  # direct-booking policy allows it (default on). Off: every suggestion
  # opens a review (lib/transactions/direct-booking.ts, accounted#130).
  direct_booking_enabled: NotRequired[bool]
  # An incoming payment that names one open customer invoice by its OCR or
  # invoice number is booked against it on arrival, without a person
  # (default off; lib/invoices/customer-payment-auto-book.ts).
  auto_book_customer_payments: NotRequired[bool]
  # Invoice settings
  invoice_prefix: str | None
  next_invoice_number: int
  # Starting ankomstnummer for the supplier-invoice (leverantorsfaktura)
  # series. Acts as a floor: get_next_arrival_number returns
  # GREATEST(MAX(arrival_number)+1, next_arrival_number). Defaults to 1.
  next_arrival_number: int
  next_delivery_note_number: int
  # Offert series (OF-nnn), allocated at insert by generate_quote_number.
  next_quote_number: int
  invoice_default_days: int
  invoice_default_notes: str | None
  # Default "Vår referens": pre-fills the per-invoice our_reference field.
  default_our_reference: str | None
  # Bookkeeping lock
  bookkeeping_locked_through: str | None
  auto_lock_period_days: int | None
  # Voucher series
  default_voucher_series: str
  # Per-source-type default voucher series map. Keys are
  # JournalEntrySourceType values; values are single uppercase letters A-Z.
  # Resolved by `lib/bookkeeping/voucher-series-resolver.ts`. Defaults to
  # all "A" entries; users can override per source via the bookkeeping
  # settings UI.
  default_voucher_series_per_source_type: dict["JournalEntrySourceType", str]
  # Company-defined display names per series letter ({"L": "Lön"}). Keys are
  # single uppercase letters A-Z, values 1 to 40 characters. Resolved by
  # `voucherSeriesLabel()` in `lib/bookkeeping/voucher-series-resolver.ts`,
  # which falls back to the Swedish presets. Display only: the booking
  # engine never reads it.
  voucher_series_labels: dict[str, str]
  # Most recently picked BAS account for supplier invoice payments: used to
  # default the mark-paid dialog so repeat payments don't force re-picking.
  last_supplier_payment_account: str | None
  # Invoice PDF settings
  ore_rounding: bool
  invoice_show_ocr: bool
  # The OCR reference carries Bankgirot's length digit before the check
  # digit (lib/invoices/ocr-reference.ts). Optional in TS: a row read before
  # the column's migration has it absent, which prints the plain form.
  invoice_ocr_length_digit: NotRequired[bool]
  invoice_show_bankgiro: bool
  invoice_show_plusgiro: bool
  invoice_show_swish: bool
  # Superseded by invoice_qr_mode: still accepted by the settings APIs, no
  # longer read when rendering an invoice.
  invoice_show_payment_qr: bool
  # The one payment QR code invoices print (default 'auto'); invoices.qr_mode
  # overrides it per invoice.
  invoice_qr_mode: InvoiceQrMode
  invoice_show_logo: bool
  # Print the article number column on the invoice PDF and send it as the
  # seller's item identifier in the e-invoice (default false, crm#1084).
  invoice_show_article_number: NotRequired[bool]
  invoice_show_company_name: bool
  invoice_company_name_position: Literal["header", "footer"]
  invoice_late_fee_text: str | None
  invoice_credit_terms_text: str | None
  # The English texts of the two above, printed on an invoice to an
  # English-language customer; null or blank prints the Swedish text
  # (lib/invoices/fine-print.ts, crm#1735). Optional: absent on a row read
  # before migration 20261109183000.
  invoice_late_fee_text_en: NotRequired[str | None]
  invoice_credit_terms_text_en: NotRequired[str | None]
  # Opt-in for the invoice payment-link feature (default false): shows the
  # payment-link field in the invoice editor and enables automatic Stripe
  # payment links on send. Enforced server-side in
  # lib/extensions/payment-links.ts, not just in the UI.
  invoice_payment_links_enabled: bool
  # The ways invoices go out, in the order the editor tries them
  # (lib/invoices/send-order.ts); null = no order chosen. Optional in TS: a
  # row read before the column's migration has it absent.
  invoice_send_order: NotRequired[list[str] | None]
  # Invoice branding (per-company colors, font, optional header/footer text).
  # Defaults preserve the legacy hardcoded palette so unbranded companies
  # render identically to the pre-branding template.
  invoice_primary_color: str  # hex #RRGGBB, default '#1a1a1a'
  invoice_accent_color: str  # hex #RRGGBB, default '#666666'
  invoice_font_family: InvoiceFontFamily
  invoice_custom_font_path: str | None
  invoice_custom_font_name: str | None
  invoice_header_text: str | None
  invoice_footer_text: str | None
  # Editable invoice email texts. null = all defaults.
  invoice_email_texts: InvoiceEmailTexts | None
  # Fixed invoice-email recipients. null and [] both mean no fixed copies
  # (the company-email fallback ended with migration 20260914110000).
  invoice_email_cc_addresses: NotRequired[list[str] | None]
  invoice_email_bcc_addresses: NotRequired[list[str] | None]
  # Reply-To for customer-facing invoice mail. null falls back to the company
  # email, then to the sending user (resolveInvoiceReplyTo).
  invoice_email_reply_to: NotRequired[str | None]
  # Automation
  send_invoice_reminders: bool
  # When send_invoice_reminders last went on (trigger-maintained); null while off.
  reminders_enabled_at: NotRequired[str | None]
  # When automatic reminder sending went on (set by Accounted only); null: each batch waits for approval.
  reminders_automatic_at: NotRequired[str | None]
  # Who turned automatic reminder sending on.
  reminders_automatic_by: NotRequired[str | None]
  reminder_days_level_1: int
  reminder_days_level_2: int
  reminder_days_level_3: int
  # Editable reminder email texts per level. null = all defaults.
  reminder_text_overrides: ReminderTextOverrides | None
  # Reminder surcharges (dröjsmålsränta + lagstadgad påminnelseavgift)
  reminder_fee_enabled: bool
  reminder_fee_amount: Decimal
  reminder_interest_rate_override: Decimal | None
  # Logo
  logo_url: str | None
  # Onboarding
  onboarding_step: int
  onboarding_complete: bool
  initial_setup_path: NotRequired["InitialSetupPath | None"]
  initial_setup_completed_at: NotRequired[str | None]
  initial_setup_dismissed_at: NotRequired[str | None]
  # Sector
  sector_slug: str | None
  # Dimensions (kostnadsställe/projekt): UI-visibility toggle only, never
  # load-bearing for correctness. Free tier (product decision 2026-07-02).
  dimensions_enabled: bool
  # Körjournal (mileage log): UI-visibility toggle only, never load-bearing
  # for correctness. The nav row also shows when mileage_trips rows exist.
  mileage_enabled: bool
  # Kundorder (sales orders): UI-visibility toggle only, never load-bearing
  # for correctness (the /sales-orders pages and APIs work regardless).
  sales_orders_enabled: bool
  # Invoice document type toggles (migration 20260912190000): hide the
  # optional invoice kinds from the UI for companies that never use them.
  # Default true. UI-visibility only, never load-bearing for correctness:
  # existing documents stay listed and the API/MCP work regardless.
  quotes_enabled: bool
  proforma_enabled: bool
  recurring_invoices_enabled: bool
  self_billing_enabled: bool
  # Self-billing on the purchase side (migration 20261022130000, crm#1367):
  # the series our självfakturor are numbered in (prefix + at least three
  # digits, assigned by the insert trigger) and the acceptance clause the
  # document prints (null = the built-in text). Optional: narrow selects and
  # rows read before the migration do not carry them.
  self_billing_prefix: NotRequired[str]
  next_self_billing_number: NotRequired[int]
  self_billing_acceptance_text: NotRequired[str | None]
  # Per-company counter behind generate_sales_order_number (OR-<n>).
  next_sales_order_number: NotRequired[int]
  # Salary payments (migration 20260508120000 + 20260703190000).
  # preferred_payment_format defaults to 'pain001' - Bankgirot Lön is
  # retired by the banks during 2026.
  preferred_payment_format: Literal["bg_lb", "pain001"]
  salary_pay_day: int
  salary_default_bank: Literal["swedbank", "seb", "handelsbanken", "nordea", "other"] | None
  # Öresavrundning (migration 20260813143000): round each net payout up to
  # whole kronor; the 0-99 öre diff books on 3740 via a derived line item.
  salary_net_rounding: bool
  # Payslip sections on the copy the employee receives (migration
  # 20260930200000): Arbetsgivarkostnad and Beräkningsunderlag. Default true;
  # the employer's own view always prints both (build-payslip-data).
  salary_payslip_show_employer_cost: bool
  salary_payslip_show_breakdown: bool
  # Regionalt stöd (migration 20261026110000): employees work at a fast
  # driftställe in a stödområde (lag 2001:1170). Snapshotted into each run's
  # calculation_params at :calculate (lib/salary/regional-support.ts).
  salary_regional_support: bool
  # Avvikelseperiod (migration 20260918120000): the month a new salary run
  # reads absence and worked days from. 'previous_month' is the common
  # Swedish setup (innevarande månads lön, föregående månads avvikelser).
  salary_deviation_period: Literal["same_month", "previous_month"]
  # Semesterår basis (migration 20260713122000): 'statutory_apr_mar'
  # (Semesterlagen 3 §, a new company's default since 20261124191700) or
  # 'calendar' (Jan to Dec, under a kollektivavtal). Cannot change while
  # open vacation-ledger rows exist.
  salary_vacation_year_basis: Literal["calendar", "statutory_apr_mar"]
  # Calculation conventions (migration 20260919120100): jsonb validated by
  # SalaryCalculationPolicySchema (lib/salary/calculation-policy.ts). The
  # column default is {} = every convention at its default = the historical
  # engine; the API stores the full object.
  salary_calculation_policy: NotRequired[dict[str, Any]]  # Partial<SalaryCalculationPolicy> (lib/salary/calculation-policy.ts, salary)
  # How the semesterlöneskuld is booked (migration 20261027213121): 'accrual'
  # (the default, trued up at the semesterårsavslut) or 'remeasure' (every
  # run books the difference to the computed liability). Changed only
  # through POST /api/salary/vacation-liability/method, which books the
  # catch-up first.
  salary_vacation_liability_method: NotRequired[VacationLiabilityMethod]
  # The ledger account the skattekonto runs on (lib/skatteverket/skattekonto-account.ts); null until chosen or derived.
  skattekonto_account: NotRequired[str | None]
  # Sandbox
  is_sandbox: bool
  # Timestamps
  created_at: str
  updated_at: str


# Bank Connection
class BankConnection(TypedDict):
  id: str
  user_id: str
  company_id: str
  bank_name: str
  provider: str
  # Enable Banking specific
  session_id: str | None
  authorization_id: str | None
  # Account info
  accounts_data: list["BankAccount"]
  # Status
  status: BankConnectionStatus
  # PSD2 PSU type chosen at authorization. Reused on reconnect so consent
  # renewals keep the account type that actually worked. NULL on legacy rows.
  psu_type: Literal["personal", "business"] | None
  # Consent
  consent_expires: str | None
  last_synced_at: str | None
  error_message: str | None
  # Initial-sync metadata. initial_sync_completed_at gates the cron's
  # first-sync 90-day backfill path independently of last_synced_at, so
  # a manual "Sync now" doesn't permanently lose the deep backfill window.
  # The returned-date columns power the "we requested X but got Y" UI when
  # an ASPSP truncates history below the requested window.
  initial_sync_completed_at: str | None
  initial_sync_requested_from: str | None
  initial_sync_returned_min_date: str | None
  initial_sync_returned_max_date: str | None
  initial_sync_lookback_days: int | None
  created_at: str
  updated_at: str


class BankAccount(TypedDict):
  uid: str  # Enable Banking account UID
  iban: str | None
  name: str | None
  currency: Currency
  balance: Decimal | None
  balance_updated_at: NotRequired[str | None]


# Cash account: first-class entity for ledger-account routing decisions.
# Backed by the cash_accounts table; bank_connections.accounts_data remains
# the source for PSD2 sync metadata + UI display until a follow-up migration
# drops it 30 days after this PR.
type CashAccountSource = Literal["enable_banking", "open_payments", "manual", "sie_import"]


# What a customer pays to. Lives on cash_accounts (migration 20260904010000)
# and is the single source for the payee printed on customer invoices; the
# per-currency map on company_settings is a trigger-maintained mirror of the
# default account per currency.
class CashAccountPayeeFields(TypedDict):
  # The bank name printed with the payment details. Not the bank the account
  # belongs to: that is bank_connections.bank_name, read through
  # lib/cash-accounts/labels.ts. A backfill or an admin may put a payee on
  # another account than the one it names.
  bank_name: str | None
  clearing_number: str | None
  account_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  swish: str | None
  iban: str | None
  bic: str | None
  bank_code: str | None
  foreign_account_number: str | None


class CashAccount(CashAccountPayeeFields):
  id: str
  company_id: str
  bank_connection_id: str | None
  external_uid: str | None  # PSD2 StoredAccount.uid
  # Raw BBAN from the bank connection (Swedish: clearing + account number,
  # no separator). Prefill only; clearing_number/account_number print.
  bban: str | None
  # The IBAN printed on customer invoices. Separate from `iban` (the bank's
  # identity of the account, written by every sync and used to re-pair on
  # reconnect) so a sync never rewrites an invoice instruction.
  payee_iban: str | None
  # True when the account may be printed as the payee on customer invoices.
  invoice_payee: bool
  name: str | None
  currency: str  # 3-char ISO; broader than Currency union to
  # tolerate future currencies without DB-driven enum drift
  ledger_account: str
  balance: Decimal | None
  available_balance: Decimal | None
  balance_updated_at: str | None
  enabled: bool
  is_primary: bool
  source: CashAccountSource
  # Optional verifikationsserie (single letter) for entries booked from this
  # account. null = follow company_settings.default_voucher_series_per_source_type.
  # See 20260902121420_cash_accounts_voucher_series.sql.
  voucher_series: str | None
  # 'card' for a company card on a liability ledger (20261028090000). Every
  # row the database returns carries it (NOT NULL DEFAULT 'bank'); optional
  # here so rows built in code before the column existed still type, and read
  # as 'bank' when absent (isCardCashAccount).
  kind: NotRequired["CashAccountKind"]
  # Card rows only: who issued the card and the last four digits of the
  # cards billed on the statement.
  card_issuer: NotRequired["CardIssuer | None"]
  card_last4: NotRequired[list[str] | None]
  created_at: str
  updated_at: str


# A bank, till or PSP clearing account, or a company card (liability side).
type CashAccountKind = Literal["bank", "card"]


# The card issuers the add-card dialog offers ('other' for the rest).
type CardIssuer = Literal["eurocard", "seb_kort", "amex", "handelsbanken", "first_card", "danske", "swedbank", "qred", "mynt", "pleo", "other"]
CARD_ISSUERS: tuple[CardIssuer, ...] = get_args(CardIssuer.__value__)


# Which cash account an invoice in `currency` prints as payee when the
# invoice does not choose one itself. One account may be the default for
# several currencies (a SEK account with an IBAN is the usual EUR payee).
class InvoicePayeeDefault(TypedDict):
  id: str
  company_id: str
  currency: Currency
  cash_account_id: str
  created_at: str
  updated_at: str


# Closed vocabulary for HOW money moved (the payment rail), classified at
# ingest by classifyTransactionMethod() (lib/transactions/transaction-method.ts).
# Mirrored by the transactions_transaction_method_check DB constraint
# (migration 20260808090000): keep the three in sync when adding a value.
type TransactionMethod = Literal[
  "card",
  "transfer",
  "bankgiro",
  "plusgiro",
  "swish",
  "autogiro",
  "e_invoice",
  "international",
  "deposit",
  "withdrawal",
  "salary",
  "fee",
  "interest",
  "adjustment",
]
TRANSACTION_METHODS: tuple[TransactionMethod, ...] = get_args(TransactionMethod.__value__)


# The title a bank row is stored with when its source gave none
# (normalizeImportedDescription in lib/transactions/external-id.ts, which
# exports it as FALLBACK_DESCRIPTION). It sits beside the row's type because
# the ledger reads it too: a row with only this title names no counterparty
# (namesCounterparty in lib/bookkeeping/counterparty-templates.ts).
TRANSACTION_FALLBACK_DESCRIPTION = "Okänd transaktion"


# Transaction
class Transaction(TypedDict):
  id: str
  user_id: str
  company_id: str
  # Source
  bank_connection_id: str | None
  external_id: str | None  # For deduplication
  # The cash account (cash_accounts row) this transaction settled on. Drives
  # per-account bank reconciliation isolation and the correct bank leg when
  # booking. Null on legacy/unresolved rows: callers fall back to currency.
  # See 20260606120000_transactions_cash_account_id.sql.
  cash_account_id: str | None
  # Details
  date: str
  description: str  # Mutable working title: user-editable while unbooked (see PATCH /api/transactions/[id])
  # Bank/PSD2 description captured at ingest, normalized (empty/whitespace and
  # the legacy "Unknown" sentinel map to the Swedish neutral). Never overwritten
  # by user title edits; source for the dedup bridge and the "restore original"
  # action. Null only for rows predating the column.
  original_description: str | None
  # Set when the user has overridden the title; null = still the bank original.
  title_edited_at: str | None
  amount: Decimal  # Positive = income, negative = expense
  currency: Currency
  # For non-SEK transactions
  amount_sek: Decimal | None
  exchange_rate: Decimal | None
  exchange_rate_date: str | None
  # Categorization
  category: TransactionCategory
  is_business: bool | None  # null = uncategorized
  # Linked invoice (for matching)
  invoice_id: str | None
  # Linked supplier invoice (for matching)
  supplier_invoice_id: str | None
  # Potential invoice match (suggested, not confirmed)
  potential_invoice_id: str | None
  # Potential supplier invoice match (suggested, not confirmed)
  potential_supplier_invoice_id: str | None
  # Potential ROT/RUT payout-request match (suggested, not confirmed): the
  # open begäran whose Skatteverket payout this income row appears to be.
  # Optional: rows fetched before migration 20260904020000 lack the column.
  potential_rot_rut_payout_request_id: NotRequired[str | None]
  # Potential journal-entry match (suggested by the reconciliation sweep, not
  # confirmed). All three set together, or all null; cleared by DB triggers
  # when the row is booked/ignored or the entry is consumed/reversed.
  potential_journal_entry_id: NotRequired[str | None]
  potential_match_method: NotRequired[str | None]
  potential_match_confidence: NotRequired[Decimal | None]
  # Bookkeeping
  journal_entry_id: str | None
  mcc_code: int | None
  merchant_name: str | None
  # Payment rail classified at ingest (or by the 20260808090100 backfill);
  # null = unclassifiable from the source data.
  transaction_method: TransactionMethod | None
  # Raw PSD2 transaction-type codes, verbatim provider evidence for the
  # classification (previously dropped at insert). Null for non-PSD2 sources.
  bank_transaction_code: str | None
  proprietary_bank_transaction_code: str | None
  # Receipt link
  receipt_id: str | None
  # Inbox/upload document pinned to this transaction (pre-categorization).
  # Propagates to document_attachments.journal_entry_id on categorize.
  document_id: str | None
  # Reconciliation
  reconciliation_method: ReconciliationMethod | None
  # User has chosen to suppress this transaction from the bank reconciliation
  # view without booking it. See migration
  # 20260529140000_transactions_is_ignored.sql for the rationale.
  is_ignored: bool
  # Import tracking
  import_source: str | None
  # The bank_file_imports batch that inserted this row (bank-file CSV/CAMT
  # import paths only). NULL for PSD2/manual/MCP rows and rows imported
  # before migration 20260820071500. Scope key for undo_bank_file_import.
  # Optional like the other late-added columns: older fixtures/readers
  # predate it.
  bank_file_import_id: NotRequired[str | None]
  reference: str | None  # OCR number, Bankgiro reference
  # Counterparty identification from PSD2 (creditor for outflows, debtor for
  # inflows). The own-account transfer detector matches `counterparty_iban`
  # against cash_accounts.iban for the same company. `counterparty_account`
  # is the BG/PG/BBAN fallback for Swedish domestic transfers without IBAN.
  counterparty_iban: str | None
  counterparty_account: str | None
  # What the bank reported beyond the booking date (20261010090100,
  # 20261011135800). Optional like the other late-added columns.
  value_date: NotRequired[str | None]
  end_to_end_id: NotRequired[str | None]
  provider_transaction_id: NotRequired[str | None]
  # The archived raw bank response this row arrived in; document_id is the receipt.
  raw_document_id: NotRequired[str | None]
  # What Open Payments' daily enrichment adds (migration 20261013190000):
  # the counterparty's organisationsnummer (digits only), the amount and
  # currency a foreign card purchase was made in (exchange_rate then holds
  # the bank's rate on a SEK account), the account balance after the row,
  # and whether the bank has enriched the row (enriched_at: when it last
  # took an enriched version). Optional like the other late-added columns.
  counterparty_org_number: NotRequired[str | None]
  instructed_amount: NotRequired[Decimal | None]
  instructed_currency: NotRequired[str | None]
  balance_after: NotRequired[Decimal | None]
  is_enriched: NotRequired[bool | None]
  enriched_at: NotRequired[str | None]
  # The buyer's two countries on a Stripe sale (migration 20261128093000),
  # ISO 3166-1 alpha-2: the billing address's and the card's, kept apart
  # because they can differ. Null on every other row.
  billing_country: NotRequired[str | None]
  card_country: NotRequired[str | None]
  # A row of a sale Stripe made as the seller to the end customer (Stripe
  # Managed Payments, migration 20261129163917): the sale, Stripe's fee, the
  # tax Stripe withheld and pays on itself, and a refund of the sale. False
  # on every other row. How such a row is booked is not decided by Accounted.
  stripe_managed_payments: NotRequired[bool]
  # Notes
  notes: str | None
  created_at: str
  updated_at: str


# Bank File Import (tracking table for file-based imports)
# 'undone' = the batch's unbooked transactions were bulk-deleted via
# undo_bank_file_import; a re-import of the same file reuses the row
# (upsert on company_id + file_hash) and moves it back to 'processing'.
type BankFileImportStatus = Literal["pending", "processing", "completed", "failed", "undone"]


# Customer
class Customer(TypedDict):
  id: str
  user_id: str
  company_id: str
  # Basic info
  name: str
  customer_type: CustomerType
  # User-assigned customer number (kundnummer) shown on invoices.
  # Free text, no uniqueness enforced in v1.
  customer_number: str | None
  # Contact
  contact_person: str | None
  email: str | None
  phone: str | None
  invoice_email_cc_addresses: list[str] | None
  invoice_email_bcc_addresses: list[str] | None
  # Address
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  # State or province of a US or Canadian address ('WA'); printed "City, ST ZIP" (lib/invoices/postal-address.ts).
  address_state: NotRequired[str | None]
  # ISO 3166-1 alpha-2 ('SE', 'DE'). Rows from before 2026-09 that the backfill could not map may still hold a name.
  country: str
  # Tax info
  org_number: str | None
  vat_number: str | None
  vat_number_validated: bool
  vat_number_validated_at: str | None
  personal_number: str | None
  # Language for customer-facing invoice PDF and email
  language: Literal["sv", "en"]
  # Payment
  default_payment_terms: int  # Days
  # Fakturareferens (crm#1200): copied into Er referens (your_reference) on a
  # new invoice to this customer when the caller states none
  # (lib/customers/invoice-reference.ts).
  invoice_reference: str | None
  # Märkning (crm#1477): copied into invoices.invoice_marking (Peppol BT-13
  # OrderReference) on a new invoice to this customer when the caller states
  # none (lib/customers/invoice-marking.ts).
  invoice_marking: str | None
  # Skickas som: the way this customer's invoices go out first (peppol,
  # kivra, billo, email), tried before company_settings.invoice_send_order
  # (lib/invoices/send-order.ts sendOrderForCustomer). Null = the company's
  # order. Optional in TS: a row read before the column's migration has it
  # absent.
  invoice_send_way: NotRequired[str | None]
  # Notes
  notes: str | None
  # "Skicka aldrig till inkasso": the daily collections batch never proposes
  # this customer's invoices. Written only by PATCH
  # /api/customers/[id]/collections-exclusion while collections is offered.
  collections_excluded: NotRequired[bool]
  # "Skicka aldrig påminnelser": the reminder sender skips this customer's invoices.
  reminders_excluded: NotRequired[bool]
  created_at: str
  updated_at: str


# Supplier
class Supplier(TypedDict):
  id: str
  user_id: str
  company_id: str
  name: str
  supplier_type: SupplierType
  email: str | None
  phone: str | None
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  # ISO 3166-1 alpha-2 ('SE', 'DE'). Rows from before 2026-09 that the backfill could not map may still hold a name.
  country: str
  org_number: str | None
  vat_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  bank_account: str | None
  iban: str | None
  bic: str | None
  clearing_number: str | None
  account_number: str | None
  default_expense_account: str | None
  default_payment_terms: int
  default_currency: str
  # The self-billing agreement with this supplier (ML 2023:200 17 kap 15 §
  # p.1): the reference a self-billing invoice prints. Null = no agreement,
  # so no self-billing invoice can be issued to it. Optional: narrow selects
  # and rows read before 20261022130000 do not carry it.
  self_billing_agreement_ref: NotRequired[str | None]
  # The supplier debits its invoices from the company account itself
  # (autogiro, account debit): new invoices inherit it and stay out of
  # to-pay lists and payments (crm#1463). Optional: narrow selects.
  auto_debit: NotRequired[bool]
  # Dimension bag {sie_dim_no: code} its new supplier invoices take when
  # they name none (accounted#144). Optional: narrow selects and rows read
  # before 20261031203517 do not carry it.
  default_dimensions: NotRequired[dict[str, str]]
  notes: str | None
  created_at: str
  updated_at: str


# Supplier payment batch (betalfil): an immutable snapshot of payment
# instructions handed to the bank as a file. Generating or downloading a
# batch books nothing; settlement stays in mark-paid / bank matching.
type SupplierPaymentBatchFormat = Literal["pain001", "bg_lb"]


type SupplierPaymentBatchStatus = Literal["created", "cancelled"]


class SupplierPaymentBatchDebtor(TypedDict):
  name: str
  org_number: str
  iban: str
  bic: str
  # Absent on batches created before the Swedbank MIG fixes (2026-08-10).
  bankgiro: NotRequired[str | None]
  # Company town for Dbtr/PstlAdr; absent on pre-TownName-fix batches.
  city: NotRequired[str | None]
  # Swedbank SignerID and Corporate Pay agreement id, present only on a
  # Swedbank debtor's batch. Absent on batches created before 2026-10-11,
  # which therefore regenerate in their original form.
  swedbank_signer_id: NotRequired[str | None]
  swedbank_corporate_pay_id: NotRequired[str | None]
  # Nordea's Signer ID, present only on a Nordea debtor's batch made since crm#1530.
  nordea_signer_id: NotRequired[str | None]
  # Nordea's CCM agreement id, present only on a Nordea debtor's batch made since 2026-11-02.
  nordea_agreement_id: NotRequired[str | None]


class SupplierPaymentBatch(TypedDict):
  id: str
  company_id: str
  user_id: str
  format: SupplierPaymentBatchFormat
  status: SupplierPaymentBatchStatus
  currency: str
  total_amount: Decimal
  item_count: int
  # pain.001 MsgId, fixed at creation; re-downloads reuse it verbatim.
  msg_id: str
  debtor_snapshot: SupplierPaymentBatchDebtor
  file_generated_at: str | None
  download_count: int
  cancelled_at: str | None
  cancelled_by: str | None
  created_at: str
  updated_at: str


type SupplierPaymentBatchPayeeType = Literal["bankgiro", "plusgiro", "bank_account"]


type SupplierPaymentBatchReferenceType = Literal["ocr", "invoice_number"]


class SupplierPaymentBatchItem(TypedDict):
  id: str
  batch_id: str
  company_id: str
  supplier_invoice_id: str
  amount: Decimal
  payment_date: str
  payee_type: SupplierPaymentBatchPayeeType
  payee_bankgiro: str | None
  payee_plusgiro: str | None
  payee_clearing: str | None
  payee_account: str | None
  payee_name: str
  # Supplier town at creation; feeds Cdtr/PstlAdr/TwnNm on IBAN-debited payments.
  payee_city: str | None
  reference_type: SupplierPaymentBatchReferenceType
  reference: str
  created_at: str


# Kundorder (sales order): the non-ledger document between agreement and
# invoice. Never books. Four-state header machine; delivery and invoicing
# progress are derived per line (see SalesOrderItem.invoiced_qty).
type SalesOrderStatus = Literal["draft", "confirmed", "completed", "cancelled"]


# Derived per-axis progress: none / partial / full.
type SalesOrderProgress = Literal["none", "partial", "full"]


class SalesOrder(TypedDict):
  id: str
  company_id: str
  user_id: str
  customer_id: str | None
  # OR-<n>, allocated at creation by generate_sales_order_number.
  order_number: str | None
  status: SalesOrderStatus
  # Proforma or quote (offert) the order was converted from, if any.
  source_invoice_id: str | None
  order_date: str
  requested_delivery_date: str | None
  # Latest registered delivery date across all lines (display only; invoices use per-line dates).
  last_delivery_date: str | None
  # Customer facts the lines were VAT-validated under; invoicing refuses when they changed.
  customer_type_snapshot: NotRequired[CustomerType | None]
  customer_vat_validated_snapshot: NotRequired[bool | None]
  currency: str
  subtotal: Decimal
  vat_amount: Decimal
  total: Decimal
  your_reference: str | None
  our_reference: str | None
  # Märkning for the order's invoices: copied from the offert or proforma it
  # was converted from, or set on the order. Null leaves each invoice to the
  # customer card's (lib/customers/invoice-marking.ts).
  invoice_marking: str | None
  notes: str | None
  default_dimensions: dict[str, str]
  confirmed_at: str | None
  completed_at: str | None
  cancelled_at: str | None
  created_at: str
  updated_at: str
  # Embeds / derived (list + detail responses)
  customer: NotRequired[Customer | None]
  items: NotRequired[list["SalesOrderItem"]]
  delivery_progress: NotRequired[SalesOrderProgress]
  invoicing_progress: NotRequired[SalesOrderProgress]


class SalesOrderItem(TypedDict):
  id: str
  company_id: str
  sales_order_id: str
  sort_order: int
  line_type: Literal["product", "text"]
  description: str
  quantity: Decimal
  # Stored: registered by the user via the deliver action.
  delivered_qty: Decimal
  # Latest delivery date registered for this line (null until delivered).
  last_delivery_date: NotRequired[str | None]
  unit: str
  unit_price: Decimal
  discount_percent: Decimal
  vat_rate: Decimal
  # NET of discount, order currency.
  line_total: Decimal
  article_id: str | None
  revenue_account: str | None
  dimensions: dict[str, str]
  created_at: str
  updated_at: str
  # Derived from linked invoice_items on non-cancelled, non-credited invoices.
  invoiced_qty: NotRequired[Decimal]
  # quantity - invoiced_qty (never negative).
  remaining_qty: NotRequired[Decimal]


class SalesOrderItemInput(TypedDict):
  id: NotRequired[str]
  line_type: NotRequired[Literal["product", "text"]]
  description: str
  quantity: Decimal
  unit: str
  unit_price: Decimal
  discount_percent: NotRequired[Decimal | None]
  vat_rate: NotRequired[Decimal]
  article_id: NotRequired[str | None]
  revenue_account: NotRequired[str | None]
  dimensions: NotRequired[dict[str, str]]


# Article (artikelregister): reusable invoice-line preset. NON-INVENTORY:
# no stock fields and no inventory postings, by deliberate design.
type ArticleType = Literal["vara", "tjanst"]


class Article(TypedDict):
  id: str
  company_id: str
  user_id: str
  # Auto-numbered per company (generate_article_number RPC); user-overridable.
  article_number: str | None
  name: str
  # English benämning for English-language invoices.
  name_en: str | None
  type: ArticleType
  unit: str
  # Always stored EXCLUDING VAT.
  price_excl_vat: Decimal
  # Default line VAT rate as an integer percent: 25 | 12 | 6 | 0.
  vat_rate: int
  # Default price currency (ISO 4217 code from the currencies table);
  # pre-fills the invoice currency when added.
  currency: str
  # Optional BAS class 1-3 posting account override. null = derive from VAT treatment.
  revenue_account: str | None
  # Margin/display only: never posted to the ledger.
  cost_price: Decimal | None
  ean: str | None
  # ROT/RUT arbetstypskod (tjänst only); pre-fills the invoice line.
  housework_type: str | None
  notes: str | None
  # Soft-delete flag. Inactive articles are hidden from pickers but keep history.
  active: bool
  created_at: str
  updated_at: str


class CreateArticleInput(TypedDict):
  name: str
  type: NotRequired[ArticleType]
  unit: NotRequired[str]
  price_excl_vat: Decimal
  vat_rate: NotRequired[int]
  currency: NotRequired[str]
  revenue_account: NotRequired[str | None]
  cost_price: NotRequired[Decimal | None]
  ean: NotRequired[str | None]
  housework_type: NotRequired[str | None]
  name_en: NotRequired[str | None]
  notes: NotRequired[str | None]
  # Optional manual article number; omit to auto-generate.
  article_number: NotRequired[str | None]


# Supplier Invoice
class SupplierInvoice(TypedDict):
  id: str
  user_id: str
  company_id: str
  supplier_id: str
  arrival_number: int
  # The supplier's own number as printed on its invoice. NULL when the
  # document carries none (a förenklad faktura, a receipt, an autogiro notice,
  # or a provider import without one), never a stand-in and never a blank
  # string (supplier_invoices_number_not_blank). arrival_number still
  # identifies the invoice in the leverantörsreskontra.
  supplier_invoice_number: str | None
  # Fortnox's own number for the invoice (löpnummer), kept when it was
  # imported from Fortnox. Vouchers imported from Fortnox cite it, and the
  # import recognises the invoice by it. NULL for every other invoice.
  fortnox_number: NotRequired[str | None]
  invoice_date: str
  due_date: str
  received_date: str
  delivery_date: str | None
  status: SupplierInvoiceStatus
  # When the invoice was attested. The overdue cron collapses 'registered' and
  # 'approved' into 'overdue', so this is the only durable attest marker: use
  # it, not the status, to tell whether approval has happened.
  approved_at: str | None
  currency: str
  exchange_rate: Decimal | None
  exchange_rate_date: str | None
  subtotal: Decimal
  subtotal_sek: Decimal | None
  vat_amount: Decimal
  vat_amount_sek: Decimal | None
  total: Decimal
  total_sek: Decimal | None
  # Per-invoice öresavrundning override (display-only). null = off.
  ore_rounding: bool | None
  vat_treatment: VatTreatment
  reverse_charge: bool
  # Under reverse charge from an EU supplier: goods (eu_goods, basis
  # 4515-4517, ruta 20) or services (eu_services, 4535-4537, ruta 21). NULL
  # books services, as every invoice did before 20261019160000. Optional:
  # narrow selects do not carry it.
  reverse_charge_kind: NotRequired[SupplierInvoiceReverseChargeKind | None]
  payment_reference: str | None
  # The payee the invoice document states (scan, Peppol or typed), validated.
  # The supplier card holds the known default; a payment compares the two.
  # Null when the document stated none. Optional: rows read before
  # 20261010090000 and narrow selects do not carry them.
  payee_bankgiro: NotRequired[str | None]
  payee_plusgiro: NotRequired[str | None]
  payee_iban: NotRequired[str | None]
  payee_bic: NotRequired[str | None]
  payee_clearing: NotRequired[str | None]
  payee_account: NotRequired[str | None]
  paid_at: str | None
  paid_amount: Decimal
  remaining_amount: Decimal
  is_credit_note: bool
  credited_invoice_id: str | None
  registration_journal_entry_id: str | None
  payment_journal_entry_id: str | None
  transaction_id: str | None
  document_id: str | None
  # Owner paid out-of-pocket; AP step is bypassed and the expense is booked
  # directly against 2893 (AB) or 2018 (EF). Status is set to 'paid' at
  # creation and mark-paid is rejected by the existing status guard.
  paid_with_private_funds: bool
  # A self-billing invoice we issued in the supplier's name (crm#1367,
  # ML 2023:200 17 kap 15 §). Its number is ours: self_billing_number is the
  # position in the company's series and supplier_invoice_number the
  # formatted number, both assigned on insert. The document is made by the
  # app from self_billing_snapshot. Optional: narrow selects and rows read
  # before 20261022130000 do not carry them.
  is_self_billed: NotRequired[bool]
  self_billing_number: NotRequired[int | None]
  self_billing_agreement_ref: NotRequired[str | None]
  self_billing_snapshot: NotRequired[dict[str, Any] | None]
  # "Inlagd i banken" (#2220): the user entered this payment in the internet
  # bank by hand; money not yet gone. A mellanlage between attesterad and
  # betald, never a status. Cleared by a DB trigger when a payment lands.
  bank_entered_at: str | None
  # "Dras automatiskt" (crm#1463): the supplier debits the invoice itself
  # (autogiro, account debit) on the due date, so there is nothing to pay;
  # settled when the debit is matched. Optional: narrow selects.
  auto_debit: NotRequired[bool]
  notes: str | None
  # Default dimensions bag ({sie_dim_no: code}, e.g. {"1":"KS01","6":"P001"})
  # applied to every generated journal line; item-level `dimensions` merge on
  # top of it for the expense lines (dimensions PR7). Stored as jsonb
  # DEFAULT '{}'. Optional in TS for pre-migration fixtures.
  default_dimensions: NotRequired[dict[str, str]]
  created_at: str
  updated_at: str
  # Relations (populated when fetched)
  supplier: NotRequired[Supplier]
  items: NotRequired[list["SupplierInvoiceItem"]]
  payments: NotRequired[list["SupplierInvoicePayment"]]


# Supplier Invoice Item
class SupplierInvoiceItem(TypedDict):
  id: str
  supplier_invoice_id: str
  sort_order: int
  description: str
  quantity: Decimal
  unit: str
  unit_price: Decimal
  line_total: Decimal
  account_number: str
  vat_code: str | None
  vat_rate: Decimal
  vat_amount: Decimal
  # Self-assessed VAT rate for omvänd skattskyldighet (0.06/0.12/0.25), null
  # for non-RC lines. The supplier charges no VAT so vat_rate stays 0; this
  # rate drives the fiktiv-moms + basbelopp booking. See the booking engine.
  reverse_charge_rate: Decimal | None
  # Periodisering: when set, the registration entry debits
  # accrual_balance_account instead of account_number, and an
  # accrual_schedules row dissolves the net amount monthly over the period:
  # 17xx is a förutbetald kostnad, 29xx an upplupen kostnad (months before
  # the invoice month, each booked on its last day). VAT is never deferred.
  # Both dates set together or not at all.
  accrual_period_start: NotRequired[str | None]
  accrual_period_end: NotRequired[str | None]
  accrual_balance_account: NotRequired[str | None]
  # Per-item dimensions bag, merged over the invoice's default_dimensions on
  # the expense line this item books to (dimensions PR7). jsonb DEFAULT '{}'.
  dimensions: NotRequired[dict[str, str]]
  # Särskild löneskatt på pensionskostnader: when true the booking engine
  # injects a self-balancing 7533 D / 2514 K pair at 24.26 % of line_total
  # (lib/bookkeeping/slp-lines.ts). Only valid on 741x pension-premium
  # accounts. Optional in TS for pre-migration fixtures.
  apply_slp: NotRequired[bool]
  created_at: str


# Supplier Invoice Payment (partial payments)
class SupplierInvoicePayment(TypedDict):
  id: str
  supplier_invoice_id: str
  payment_date: str
  amount: Decimal
  currency: str
  exchange_rate: Decimal | None
  exchange_rate_difference: Decimal
  journal_entry_id: str | None
  transaction_id: str | None
  notes: str | None
  created_at: str
  # Set by GET /api/supplier-invoices/[id] on a row that is a plain link to
  # an existing verifikat, which "Koppla bort" can take back.
  can_unlink_voucher: NotRequired[bool]


# Invoice Payment (partial payments)
class InvoicePayment(TypedDict):
  id: str
  user_id: str
  company_id: str
  invoice_id: str
  payment_date: str
  amount: Decimal
  currency: str
  exchange_rate: Decimal | None
  exchange_rate_difference: Decimal
  journal_entry_id: str | None
  transaction_id: str | None
  notes: str | None
  created_at: str


# Invoice
class Invoice(TypedDict):
  id: str
  user_id: str
  company_id: str
  customer_id: str
  # Invoice number (auto-generated at first send; null while draft)
  invoice_number: str | None
  # Dates
  invoice_date: str
  due_date: str
  delivery_date: str | None
  # Status
  status: InvoiceStatus
  # Currency
  currency: Currency
  # Exchange rate (if non-SEK)
  exchange_rate: Decimal | None
  exchange_rate_date: str | None
  # Amounts
  subtotal: Decimal
  subtotal_sek: Decimal | None
  vat_amount: Decimal
  vat_amount_sek: Decimal | None
  total: Decimal
  total_sek: Decimal | None
  # Per-invoice öresavrundning override (display-only). null = inherit company_settings.ore_rounding.
  ore_rounding: bool | None
  # VAT
  vat_treatment: VatTreatment
  vat_rate: Decimal
  moms_ruta: str | None  # For Swedish VAT reporting (05, 39, 40, etc.)
  # Per-invoice treatment (#2906, migration 20260927223000): what the invoice
  # itself states about its supply, validated by resolveInvoiceVatRules. Null
  # = the customer decides. delivery_country is where the GOODS were
  # transported (ISO alpha-2); under an export / reverse_charge header it
  # books the goods accounts 3105 / 3108 instead of the services ones
  # 3305 / 3308. reverse_charge_domestic (crm#1007, migration
  # 20261005220322) is construction services, 3231 / ruta 41. Optional in TS
  # for pre-migration fixtures.
  vat_treatment_override: NotRequired[InvoiceVatTreatmentOverride | None]
  delivery_country: NotRequired[str | None]
  # Räntefaktura (migration 20261127160500). On an invoice paid late: the
  # räntefaktura that charges its dröjsmålsränta, set once (null = not
  # charged). On the räntefaktura itself: true, so it earns no dröjsmålsränta
  # and prints no late-payment terms. Optional in TS for pre-migration
  # fixtures.
  late_interest_invoice_id: NotRequired[str | None]
  is_late_interest_invoice: NotRequired[bool]
  # Reference
  your_reference: str | None
  our_reference: str | None
  # Fakturamärkning: buyer-required marking (cost center, project, PO label),
  # separate from your_reference (Er referens = contact person). Printed on
  # the PDF and mapped to Peppol BT-13 OrderReference. Optional in
  # TS for pre-migration fixtures.
  invoice_marking: NotRequired[str | None]
  # Leveransadress (crm#1547, migration 20261031109700): where the goods go
  # when not to the invoice address. Printed on the PDF, Peppol BG-13;
  # informational (VAT follows delivery_country). Optional in TS for
  # pre-migration rows.
  delivery_address: NotRequired[InvoiceDeliveryAddress | None]
  # Optional online payment link (pasted by the user, e.g. a Stripe Payment
  # Link). Rendered as a "Betala online" button in the invoice email and as a
  # QR code + link on the PDF. Never copied to derived documents (credit
  # notes, conversions, recurring invoices). Optional in TS for pre-migration
  # fixtures.
  payment_link_url: NotRequired[str | None]
  # Stripe Payment Link id (plink_...) when the link above was auto-created by
  # the Stripe extension; NULL for manually pasted links. Deterministic
  # matching key for checkout.session.completed events and the handle used to
  # deactivate the link on credit/paid.
  stripe_payment_link_id: NotRequired[str | None]
  # Per-invoice opt-out for automatic payment link creation on send.
  payment_link_auto: NotRequired[bool]
  # Per-invoice payee (migration 20260904011000): the bank account this
  # invoice asks the customer to pay to (null = the per-currency default),
  # and its payee fields frozen when chosen and refreshed at issue. Issued
  # invoices print from payment_details; the resolver falls back to the
  # company default when it is null.
  payment_cash_account_id: NotRequired[str | None]
  payment_details: NotRequired[InvoicePaymentAccount | None]
  # Per-invoice QR code choice (migration 20261004004343); null inherits
  # company_settings.invoice_qr_mode. Optional in TS for pre-migration fixtures.
  qr_mode: NotRequired[InvoiceQrMode | None]
  # Notes
  notes: str | None
  # Reverse charge text (auto-added for EU B2B)
  reverse_charge_text: str | None
  # Credit note reference
  credited_invoice_id: str | None
  # On a cancelled credit note: when its credit was undone (Ångra
  # kreditering, lib/invoices/uncredit-invoice.ts, migration
  # 20261127170000). Optional in TS for pre-migration fixtures.
  credit_undone_at: NotRequired[str | None]
  # Autogiro: the payer number the invoice is debited on. Follows the
  # customer's active mandate while a draft and freezes at issue (migration
  # 20261025084700_autogiro.sql); null = paid by the customer, never debited.
  autogiro_payer_number: NotRequired[str | None]
  # Document type (invoice, proforma, delivery_note, quote)
  document_type: InvoiceDocumentType
  # Conversion tracking (proforma / quote -> invoice)
  converted_from_id: str | None
  # Quotes (offert) only. valid_until is the authoritative expiry date
  # (due_date mirrors it because the column is NOT NULL); quote_status is
  # NULL on every other document type. Optional in TS for pre-migration
  # fixtures.
  valid_until: NotRequired[str | None]
  quote_status: NotRequired[QuoteStatus | None]
  quote_decided_at: NotRequired[str | None]
  # Kundorder this invoice was created from (sales_orders.id). Header-level
  # provenance only; the per-line link is invoice_items.sales_order_item_id.
  sales_order_id: NotRequired[str | None]
  # Self-billing received (mottagen självfaktura, ML 17 kap 15§). When
  # `is_self_billed` is true the customer issued the invoice on our behalf;
  # for us it is a sale. The counterparty's number lives in
  # `external_invoice_number` and our own `invoice_number` stays null so we
  # never consume our löpnummerserie (BFL 5 kap 6§).
  is_self_billed: NotRequired[bool]
  external_invoice_number: NotRequired[str | None]
  self_billing_agreement_ref: NotRequired[str | None]
  received_date: NotRequired[str | None]
  # Verifikation produced when the invoice was booked (registration entry).
  # Lets the payment flow detect an already-booked sale and clear 1510 rather
  # than re-recognising revenue.
  journal_entry_id: NotRequired[str | None]
  # Payment tracking
  paid_at: str | None
  paid_amount: Decimal | None
  remaining_amount: Decimal
  # ROT/RUT-avdrag claim info. `deduction_total` is the sum of the per-item
  # deduction_amount and equals the 1513 debit on the verifikation. The
  # personnummer is stored only as AES-256-GCM ciphertext + the last four
  # digits (PII isolation). All three fields are null/0 on invoices with
  # no ROT/RUT lines. Optional in TypeScript to keep legacy fixtures
  # (pre-migration) valid: treat undefined the same as 0/null.
  deduction_total: NotRequired[Decimal]
  deduction_personnummer_encrypted: NotRequired[str | None]
  deduction_personnummer_last4: NotRequired[str | None]
  # The part of `deduction_total` Skatteverket refused and that was moved
  # back onto the customer by a rot_rut_reclaim voucher (debit 1510 / credit
  # 1513). The document keeps its printed deduction; the customer share is
  # total - deduction_total + deduction_reclaimed_total (customer-share.ts).
  # NOT NULL DEFAULT 0 in the schema; optional here for legacy fixtures.
  deduction_reclaimed_total: NotRequired[Decimal]
  # Default dimensions bag ({sie_dim_no: code}) applied to every journal line
  # generated from this invoice (issuance, payment, credit); item-level
  # `dimensions` merge on top for the revenue lines (dimensions PR7).
  # jsonb DEFAULT '{}'. Optional in TS for pre-migration fixtures.
  default_dimensions: NotRequired[dict[str, str]]
  created_at: str
  updated_at: str
  # Relations (populated when fetched)
  customer: NotRequired[Customer]
  items: NotRequired[list["InvoiceItem"]]
  payments: NotRequired[list[InvoicePayment]]


# email: sent from Accounted. manual: marked sent, delivered elsewhere.
# import: the invoice's own PDF from the previous system (Fortnox), archived
# when the invoice was migrated; no recipients or message.
type InvoiceDeliveryChannel = Literal["email", "manual", "import"]


type InvoiceDeliveryStatus = Literal["preparing", "pending", "sent", "failed", "marked_sent"]


# Delivery outcome reported by the email provider after the send itself
# succeeded. The delivery keeps an aggregate outcome and, when the provider
# identifies affected recipients, outcomes keyed by stable To/CC positions.
# `null` means no report has arrived yet.
type InvoiceDeliveryProviderStatus = Literal["delayed", "delivered", "complained", "bounced", "failed", "suppressed"]


class InvoiceDeliveryRecipientStatus(TypedDict):
  status: InvoiceDeliveryProviderStatus
  status_at: str


# PII-free recipient references. `to:1` is the first immutable To address and
# `cc:1` the first immutable CC address. BCC recipients are never exposed.
# Keys are the TS template literals `to:${number}` | `cc:${number}`.
type InvoiceDeliveryRecipientStatuses = dict[str, InvoiceDeliveryRecipientStatus]


class InvoiceDelivery(TypedDict):
  id: str
  company_id: str
  user_id: str | None
  invoice_id: str
  channel: InvoiceDeliveryChannel
  status: InvoiceDeliveryStatus
  to_addresses: list[str]
  cc_addresses: list[str]
  bcc_addresses: list[str]
  reply_to: str | None
  from_name: str | None
  subject: str | None
  body_text: str | None
  body_html: str | None
  provider: str | None
  provider_message_id: str | None
  provider_status: InvoiceDeliveryProviderStatus | None
  provider_status_at: str | None
  provider_status_detail: str | None
  provider_recipient_statuses: InvoiceDeliveryRecipientStatuses
  error_code: str | None
  document_attachment_id: str | None
  attachment_filename: str | None
  attachment_content_type: str | None
  attachment_sha256: str | None
  sent_at: str | None
  failed_at: str | None
  retention_expires_at: str
  pii_redacted_at: str | None
  created_at: str
  updated_at: str


# The skattereduktion an invoice line can carry (invoice_items.deduction_type,
# rot_rut_payout_requests.deduction_type). ROT and RUT are the two husavdrag
# Skatteverket handles in "Rot och rut: företag"; gron_teknik is the separate
# skattereduktion för grön teknik (e-tjänst "Grön teknik: företag"). The
# rot_rut_* table, route and column names are kept for wire stability.
# Runtime list, labels and rates: lib/bookkeeping/rot-rut-rules.ts.
type DeductionType = Literal["rot", "rut", "gron_teknik"]


# Invoice Item
class InvoiceItem(TypedDict):
  id: str
  invoice_id: str
  # Order
  sort_order: int
  # Line kind. 'product' is a normal billable line; 'text' is a free-text or
  # blank spacer row that carries only a description: no amounts, excluded from
  # totals and bookkeeping. Optional in TS for legacy rows (defaults to
  # 'product' in Postgres).
  line_type: NotRequired[Literal["product", "text"]]
  # Description
  description: str
  # Quantity
  quantity: Decimal
  unit: str  # 'st', 'tim', 'dag', etc.
  # Price
  unit_price: Decimal
  # Percentage discount on the line (0-100). line_total and vat_amount are
  # stored NET of this discount (lib/bookkeeping/invoice-line-amounts.ts). Optional in
  # TS for pre-migration fixtures; treat undefined the same as 0.
  discount_percent: NotRequired[Decimal]
  # Calculated (net of discount_percent)
  line_total: Decimal
  # Per-line VAT
  vat_rate: Decimal
  vat_amount: Decimal
  # Article linkage. `article_id` is a soft back-reference to the source
  # article (for the "Affärshändelser" history view); `revenue_account` is the
  # BAS class 1-3 posting account frozen-copied from the article at line-create time.
  # null `revenue_account` preserves the legacy "derive from VAT treatment"
  # booking in generatePerRateLines().
  article_id: NotRequired[str | None]
  revenue_account: NotRequired[str | None]
  # The article's number, frozen-copied at line-create time like revenue_account
  # (crm#1084). Printed when company_settings.invoice_show_article_number is on;
  # null on free-text rows and on lines written before the column existed.
  article_number: NotRequired[str | None]
  # Kundorder line this invoice line was created from. The order line's
  # invoiced quantity is DERIVED from these links (never stored), so an
  # edit that drops the link would free the quantity for double invoicing:
  # every write path round-trips it.
  sales_order_item_id: NotRequired[str | None]
  # Periodisering: when set, the revenue entry credits
  # accrual_balance_account instead of the line's revenue account, and an
  # accrual_schedules row dissolves the net amount monthly over the period:
  # 29xx is a förutbetald intäkt, 17xx an upplupen intäkt (months before the
  # invoice month, each booked on its last day). Output VAT is never
  # deferred. Both dates set together or not at all. Not combinable with
  # ROT/RUT or text lines.
  accrual_period_start: NotRequired[str | None]
  accrual_period_end: NotRequired[str | None]
  accrual_balance_account: NotRequired[str | None]
  # Skattereduktion (ROT/RUT-avdrag, or grön teknik). When `deduction_type`
  # is set, the system computes `deduction_amount` from the rules in
  # lib/bookkeeping/rot-rut-rules.ts and posts the receivable to BAS 1513
  # (Skatteverket). The whole flagged line is the base: ROT/RUT flag labour
  # lines only, grön teknik flags labour and material lines.
  #
  # All fields are optional in TypeScript even though Postgres has
  # defaults: legacy rows pulled before the schema change carry
  # `undefined` in JS land, and many existing test fixtures predate the
  # ROT/RUT migration. Treat undefined the same as null/0 throughout.
  deduction_type: NotRequired[DeductionType | None]
  deduction_amount: NotRequired[Decimal]
  labor_hours: NotRequired[Decimal | None]
  # Skatteverket arbetstypskod (e.g. 'BYGG', 'STAD', 'INSTALLATION_SOLCELLER').
  # See ROT_WORK_TYPES / RUT_WORK_TYPES / GRON_TEKNIK_WORK_TYPES. For grön
  # teknik it also decides the rate (15 or 50 %).
  work_type: NotRequired[str | None]
  # Fastighetsbeteckning. Required for ROT and grön teknik, optional for RUT.
  housing_designation: NotRequired[str | None]
  # Lägenhetsnummer. Optional, used for ROT in flerbostadshus.
  apartment_number: NotRequired[str | None]
  # Bostadsrättsföreningens orgnr. ROT i bostadsrätt reports lägenhetsnummer
  # + BRF orgnr instead of fastighetsbeteckning (Begaran.xsd: BrfOrgNr).
  brf_org_number: NotRequired[str | None]
  # Per-item dimensions bag, merged over the invoice's default_dimensions on
  # the revenue line this item books to (dimensions PR7). jsonb DEFAULT '{}'.
  dimensions: NotRequired[dict[str, str]]
  created_at: str


# Rot/rut payout request (begäran om utbetalning, Skatteverkets husavdragstjänst).
# One row per generated HUS XML file; items link the invoices whose 1513
# receivable the file requests. See lib/invoices/rot-rut-file.ts.
type RotRutPayoutRequestStatus = Literal["generated", "submitted", "paid", "partially_paid", "rejected", "cancelled"]


# Recurring Invoice Schedule (template + monthly cadence)
type RecurringInvoiceScheduleStatus = Literal["active", "paused"]


class RecurringInvoiceSchedule(TypedDict):
  id: str
  company_id: str
  user_id: str
  customer_id: str
  name: str
  # Day-of-month anchor, 1-31. Clamped to last day of month in shorter
  # months (handled by computeNextRunDate).
  day_of_month: int
  # Months between runs: 1 = monthly, 3 = quarterly, 6 = half-yearly,
  # 12 = yearly. next_run_date is the month anchor the interval advances from.
  interval_months: int
  # Whole hour (0-23) in Europe/Stockholm time at which the schedule sends.
  # The hourly cron only fires schedules matching the current Stockholm hour.
  send_hour: int
  payment_terms_days: int
  currency: Currency
  your_reference: str | None
  our_reference: str | None
  # May use {månad}, {år}, {periodstart} ... (lib/invoices/recurring-placeholders.ts),
  # substituted when the invoice is spawned.
  notes: str | None
  # First day of the billing period the next generated invoice covers;
  # advanced by interval_months after every run. null = no period.
  period_start: NotRequired[str | None]
  # Dimension bag {sie_dim_no: code} copied onto every generated invoice's
  # default_dimensions at spawn time.
  default_dimensions: NotRequired[dict[str, str]]
  auto_send: bool
  status: RecurringInvoiceScheduleStatus
  next_run_date: str
  last_run_at: str | None
  last_invoice_id: str | None
  last_run_warning: str | None
  generated_count: int
  created_at: str
  updated_at: str
  # Relations
  customer: NotRequired[Customer]
  items: NotRequired[list["RecurringInvoiceScheduleItem"]]


class RecurringInvoiceScheduleItem(TypedDict):
  id: str
  schedule_id: str
  sort_order: int
  # 'text' = free-text/blank row copied onto the invoice as a text row
  # (description only, no amounts). Rows from before the column default to
  # 'product'.
  line_type: NotRequired[Literal["product", "text"]]
  description: str
  quantity: Decimal
  unit: str
  unit_price: Decimal
  # null = inherit customer's default VAT rate at spawn time (the linked
  # article's rate when the customer may carry it)
  vat_rate: Decimal | None
  # Per-item bag copied onto the generated invoice_items.dimensions; merges
  # over the schedule default on that item's revenue line.
  dimensions: NotRequired[dict[str, str]]
  # Article the line was picked from; the spawn copies it (with the article's
  # number and revenue account) onto the generated invoice line. Undefined
  # until migration 20261101003800 has run.
  article_id: NotRequired[str | None]
  created_at: str


# Form types for creating/updating
class CreateCustomerInput(TypedDict):
  name: str
  customer_type: CustomerType
  customer_number: NotRequired[str | None]
  contact_person: NotRequired[str | None]
  email: NotRequired[str]
  phone: NotRequired[str]
  invoice_email_cc_addresses: NotRequired[list[str] | None]
  invoice_email_bcc_addresses: NotRequired[list[str] | None]
  address_line1: NotRequired[str]
  address_line2: NotRequired[str]
  postal_code: NotRequired[str]
  city: NotRequired[str]
  address_state: NotRequired[str]
  country: NotRequired[str]
  org_number: NotRequired[str]
  vat_number: NotRequired[str]
  personal_number: NotRequired[str | None]
  language: NotRequired[Literal["sv", "en"]]
  default_payment_terms: NotRequired[int]
  invoice_reference: NotRequired[str | None]
  invoice_marking: NotRequired[str | None]
  # Skickas som; null follows the company's send order.
  invoice_send_way: NotRequired[str | None]
  notes: NotRequired[str]


class CreateSupplierInput(TypedDict):
  name: str
  supplier_type: SupplierType
  email: NotRequired[str]
  phone: NotRequired[str]
  address_line1: NotRequired[str]
  address_line2: NotRequired[str]
  postal_code: NotRequired[str]
  city: NotRequired[str]
  country: NotRequired[str]
  org_number: NotRequired[str]
  vat_number: NotRequired[str]
  bankgiro: NotRequired[str]
  plusgiro: NotRequired[str]
  bank_account: NotRequired[str]
  iban: NotRequired[str]
  bic: NotRequired[str]
  clearing_number: NotRequired[str]
  account_number: NotRequired[str]
  default_expense_account: NotRequired[str]
  default_payment_terms: NotRequired[int]
  default_currency: NotRequired[str]
  # The self-billing agreement with the supplier (crm#1367); empty clears it.
  self_billing_agreement_ref: NotRequired[str | None]
  # The supplier debits its invoices itself (crm#1463).
  auto_debit: NotRequired[bool]
  # Tags its new supplier invoices take when they name none (accounted#144); {} clears.
  default_dimensions: NotRequired[dict[str, str]]
  notes: NotRequired[str]


class CreateTransactionInput(TypedDict):
  date: str
  description: str
  amount: Decimal
  currency: Currency
  category: NotRequired[TransactionCategory]
  is_business: NotRequired[bool]
  notes: NotRequired[str]


# API Response types
class ApiResponse[T](TypedDict):
  data: NotRequired[T]
  error: NotRequired[str]


class ArchiveEstimate(TypedDict):
  total_bytes: int
  document_bytes: int
  document_count: int


# VAT validation response
class VatValidationResult(TypedDict):
  valid: bool
  name: NotRequired[str]
  address: NotRequired[str]
  country_code: NotRequired[str]
  vat_number: NotRequired[str]
  error: NotRequired[str]
  # VIES gave no verdict (member state down or throttled): not "invalid".
  unavailable: NotRequired[bool]


# Exchange rate response. `currency` is any code Riksbanken has a series for
# (RIKSBANKEN_CURRENCIES), which is wider than the bookable Currency set: a
# bank row can arrive in a currency the app cannot invoice in.
class ExchangeRate(TypedDict):
  currency: str
  rate: Decimal
  date: str


# ============================================================
# BAS Kontoplan & Bookkeeping Types
# ============================================================
# Risk levels for mapping rules
type RiskLevel = Literal["NONE", "LOW", "MEDIUM", "HIGH", "VERY_HIGH"]


# Account types
type AccountType = Literal["asset", "equity", "liability", "revenue", "expense", "untaxed_reserves"]


type NormalBalance = Literal["debit", "credit"]


type PlanType = Literal["k1", "full_bas"]


# Journal entry source
type JournalEntrySourceType = Literal[
  "manual",
  "bank_transaction",
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "credit_note",
  "salary_payment",
  "opening_balance",
  "year_end",
  "storno",
  "correction",
  "import",
  "system",
  # A verifikat booked from a Skatteverket skattekonto row.
  "tax_account",
  "inbox_item",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "supplier_invoice_privately_paid",
  "supplier_credit_note",
  "currency_revaluation",
  "reminder_fee",
  "accrual",
  "result_appropriation",
  "rot_rut_payout",
  "vat_settlement",
  "stripe_payout",
  "webshop_order",
  "expense_claim",
  "expense_payout",
  # Skatteverket refused (part of) a ROT/RUT begäran: the refused share moves
  # from 1513 back onto the customer (debit 1510 / credit 1513) and the
  # invoice reopens for that amount. lib/invoices/rot-rut-reclaim.ts.
  "rot_rut_reclaim",
  # One point-of-sale business day booked as its daily takings voucher
  # (gemensam verifikation, BFL 5 kap 6 §). lib/pos-sales/book-day.ts.
  "pos_daily_sales",
  # A collections provider's payout: the payout account against the clearing
  # account the collected payments were booked to, plus the provider's
  # deductions. lib/collections/settlements.ts.
  "collection_settlement",
  # Kundförlust: befarad reserve (6352/1519) and its release, konstaterad
  # write-off (6351 + 26xx / 1510) and a recovery (3950 + 26xx).
  # lib/customer-loss.
  "customer_loss",
  # Kvittning: a customer invoice settled against a supplier invoice of the
  # same counterparty (Dr 244x / Cr 151x, VAT untouched).
  # lib/invoices/counterparty-setoff.
  "counterparty_setoff",
  # A migrated invoice's household deduction moved from 1510 onto 1513
  # (debit 1513 / credit 1510), the claim on Skatteverket an invoice issued
  # here books on day one. lib/invoices/migrated-deduction-apply.ts.
  "rot_rut_reclassification",
]


# Journal entry status
type JournalEntryStatus = Literal["draft", "posted", "reversed", "cancelled"]


# Mapping rule type
type MappingRuleType = Literal["mcc_code", "merchant_name", "description_pattern", "amount_threshold", "combined"]


# BAS Account
class BASAccount(TypedDict):
  id: str
  user_id: str
  company_id: str
  account_number: str
  account_name: str
  account_class: int
  account_group: str
  account_type: AccountType
  normal_balance: NormalBalance
  plan_type: PlanType
  is_active: bool
  is_system_account: bool
  default_vat_code: str | None
  # Per-account default VAT rate for booking lines (0/0.06/0.12/0.25).
  # null = no default (line keeps its own rate). Öresavrundning (3740) = 0.
  default_vat_rate: Decimal | None
  default_vat_treatment: AccountVatTreatment | None
  # Momsruta override for 26xx VAT accounts; null = BAS mapping by number.
  vat_box: AccountVatBox | None
  # OSS (unionsordningen): the other EU country the account is for, and that
  # country's VAT rate in percent on a sales account (lib/vat/oss-accounts.ts).
  # Optional: only the reads that need them select them.
  oss_country: NotRequired[str | None]
  oss_vat_rate: NotRequired[Decimal | None]
  description: str | None
  sru_code: str | None
  k2_excluded: bool
  sort_order: int
  created_at: str
  updated_at: str


# Fiscal Period (Räkenskapsår)
class FiscalPeriod(TypedDict):
  id: str
  user_id: str
  company_id: str
  name: str
  period_start: str
  period_end: str
  is_closed: bool
  closed_at: str | None
  # Closed via "klarmarkera": the bokslut was done in a previous bookkeeping
  # system, so the period is closed here without a closing entry of its own.
  # Optional: rows predate the column on some cached readers.
  closed_externally: NotRequired[bool]
  locked_at: str | None
  # The SIE import (sie_imports.id) whose run, or undo, holds this year until
  # it is completed, undone or failed. The year cannot be locked or closed
  # meanwhile (guard_sie_period_hold). Optional: not every reader selects it.
  import_hold: NotRequired[str | None]
  retention_expires_at: str | None
  opening_balances_set: bool
  closing_entry_id: str | None
  opening_balance_entry_id: str | None
  opening_balance_review_import_id: NotRequired[str | None]
  opening_balance_review_token: NotRequired[str | None]
  opening_balance_review_entry_id: NotRequired[str | None]
  opening_balance_review_reason: NotRequired[Literal["import", "undo"] | None]
  previous_period_id: str | None
  tax_depreciation_method: NotRequired[Literal["rakenskapsenlig", "restvarde"] | None]
  tax_depreciation_rule: NotRequired[Literal["huvudregel_30", "kompletteringsregel_20"] | None]
  tax_depreciation_opening_value: NotRequired[Decimal | None]
  tax_depreciation_base: NotRequired[Decimal | None]
  tax_depreciation_deduction: NotRequired[Decimal | None]
  tax_depreciation_closing_value: NotRequired[Decimal | None]
  tax_depreciation_calculation: NotRequired[dict[str, Any] | None]
  created_at: str
  updated_at: str


# Journal Entry (Verifikation)
class JournalEntry(TypedDict):
  id: str
  user_id: str
  company_id: str
  fiscal_period_id: str
  voucher_number: int
  voucher_series: str
  entry_date: str
  description: str
  source_type: JournalEntrySourceType
  source_id: str | None
  status: JournalEntryStatus
  committed_at: str | None
  reversed_by_id: str | None
  reverses_id: str | None
  correction_of_id: str | None
  attachment_urls: list[str] | None
  notes: str | None
  commit_method: str | None
  # WHO relayed the commit; complements commit_method = HOW. Stamped at
  # commit time since migration 20260619120000. actor_type is NULL or one of
  # 'user' | 'api_key' | 'mcp_oauth' | 'cron' | 'system' | 'agent_chat' |
  # 'service_account'
  # (the DB CHECK is the authority); actor_label is a credential snapshot
  # (e.g. the API key name).
  committed_actor_type: str | None
  committed_actor_label: str | None
  # The person who posted it (auth.uid(), or user_id for a trusted backend
  # caller; migration 20260929220100). NULL on drafts and older entries.
  committed_by: NotRequired[str | None]
  rubric_version: str | None
  source_voucher_series: str | None
  source_voucher_number: int | None
  created_at: str
  updated_at: str
  # Relations
  lines: NotRequired[list["JournalEntryLine"]]
  # Set by list_fiscal_period_entries_with_related when the entry was
  # returned as a follow-up from a different fiscal period than the one
  # being viewed. Absent from plain PostgREST responses.
  out_of_period: NotRequired[bool]


# Journal Entry Line
class JournalEntryLine(TypedDict):
  id: str
  journal_entry_id: str
  account_number: str
  account_id: str | None
  debit_amount: Decimal
  credit_amount: Decimal
  currency: str
  amount_in_currency: Decimal | None
  exchange_rate: Decimal | None
  line_description: str | None
  tax_code: str | None
  # SIE dimension map {sie_dim_no: object_code}, e.g. {"1":"KS01","6":"P001"}.
  # Source of truth; cost_center/project mirror keys '1'/'6'. Optional so
  # pre-migration fixtures and partial selects stay type-valid.
  dimensions: NotRequired[dict[str, str]]
  cost_center: str | None
  project: str | None
  sort_order: int
  created_at: str


# ── Periodisering (accrual schedules) ─────────────────────────
# One schedule per deferred invoice line: the net amount sits on a 17xx/29xx
# interim account and dissolves to the P&L account via monthly 'accrual'
# entries. See lib/bookkeeping/accruals/.
type AccrualDirection = Literal["expense", "revenue"]


type AccrualScheduleStatus = Literal["active", "completed", "cancelled"]


type AccrualScheduleSourceKind = Literal["invoice", "manual"]


type AccrualInstallmentStatus = Literal["pending", "posted", "cancelled"]


# What "Ändra periodisering" answers: the months not yet posted, now and
# after the re-plan (replanRemainingInstallments).
class AccrualReplanMonth(TypedDict):
  period_month: str
  amount: Decimal
  # The day the month books on: its release date, never before the posting floor or the lock date.
  booking_date: str


class AccrualReplanResult(TypedDict):
  accrual_schedule_id: str
  period_start: str
  period_end_before: str
  period_end_after: str
  release_day_before: int | None
  release_day_after: int | None
  # Total minus the posted months: what the months not yet posted share.
  remaining_amount: Decimal
  before: list[AccrualReplanMonth]
  after: list[AccrualReplanMonth]
  # Months booked right after the re-plan because their day has come (commit only).
  posted_now: NotRequired[int]


class AccrualSchedule(TypedDict):
  id: str
  user_id: str
  company_id: str
  direction: AccrualDirection
  source_kind: NotRequired[AccrualScheduleSourceKind]
  supplier_invoice_id: str | None
  supplier_invoice_item_id: str | None
  invoice_id: str | None
  invoice_item_id: str | None
  # Interim balance account (17xx förutbetald or 29xx upplupen for expense,
  # 29xx förutbetald or 17xx upplupen for revenue) and the P&L account each
  # installment dissolves to. Strings, like all accounts.
  balance_account: str
  target_account: str
  # Net SEK amount as booked (ex VAT). Always equals the sum of installments.
  total_amount: Decimal
  period_start: str
  period_end: str
  months: int
  origin_journal_entry_id: str | None
  # Dissolution entries are never dated before this (= origin entry date).
  posting_floor_date: str
  # Day of the month each deferral month dissolves on (1-31, clamped to the
  # month's last day); null = the first of the month. Never set on an
  # upplupen kostnad, which books on each month's last day. Optional in TS
  # for pre-migration fixtures.
  release_day: NotRequired[int | None]
  status: AccrualScheduleStatus
  description: str | None
  # Dimensions bag ({sie_dim_no: object_code}) copied from the origin line
  # (invoice default_dimensions merged with the item bag); carried onto both
  # dissolution lines. jsonb DEFAULT '{}'. Optional in TS for pre-migration
  # fixtures.
  dimensions: NotRequired[dict[str, str]]
  created_at: str
  updated_at: str
  # Relations
  installments: NotRequired[list["AccrualScheduleInstallment"]]


class AccrualScheduleInstallment(TypedDict):
  id: str
  user_id: str
  company_id: str
  schedule_id: str
  # First day of the calendar month the installment belongs to.
  period_month: str
  amount: Decimal
  status: AccrualInstallmentStatus
  journal_entry_id: str | None
  posted_at: str | None
  last_error: str | None
  created_at: str
  updated_at: str


# Mapping Rule
class MappingRule(TypedDict):
  id: str
  user_id: str | None
  company_id: str | None
  rule_name: str
  rule_type: MappingRuleType
  priority: int
  # Matching
  mcc_codes: list[int] | None
  merchant_pattern: str | None
  description_pattern: str | None
  amount_min: Decimal | None
  amount_max: Decimal | None
  # Targets
  debit_account: str | None
  credit_account: str | None
  vat_treatment: str | None
  vat_debit_account: str | None
  vat_credit_account: str | None
  # Risk
  risk_level: RiskLevel
  default_private: bool
  requires_review: bool
  confidence_score: Decimal
  # Capitalization
  capitalization_threshold: Decimal | None
  capitalized_debit_account: str | None
  # Source tracking
  source: Literal["auto", "user_description", "system"]
  user_description: str | None
  template_id: str | None
  # Meta
  is_active: bool
  created_at: str
  updated_at: str


# Mapping engine result
class MappingResult(TypedDict):
  rule: MappingRule | None
  template_id: NotRequired[str]
  debit_account: str
  credit_account: str
  risk_level: RiskLevel
  confidence: Decimal
  requires_review: bool
  default_private: bool
  vat_lines: list["VatJournalLine"]
  all_lines_complete: NotRequired[bool]  # when true, vat_lines contains ALL non-settlement lines
  description: str
  # Set when a matched counterparty template's learned direction contradicts
  # the transaction sign (e.g. an incoming refund matching an expense-learned
  # template). The result is mirrored and review-gated, and must never be
  # learned back into the template (it would flip the learned accounts).
  # Also set when a category is booked against its own direction (money out
  # on an income category, money in on an expense category): the person chose
  # it, so it is not review-gated, but it is a mirrored pair all the same and
  # no rule or template learns from it.
  direction_mismatch: NotRequired[bool]
  # Dimensions bag applied to the business (expense/revenue) lines of the
  # generated entry: a single-pair counterparty template's learned bag or an
  # explicit categorize param (dimensions PR7). Bank/VAT lines stay untagged.
  # With all_lines_complete it can only be the explicit param (a pattern's
  # learned bags live on its lines), and it overrides the bag of every
  # business_line per key.
  dimensions: NotRequired[dict[str, str]]


# VAT journal line (auto-generated)
class VatJournalLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  description: str
  # Set on business-type lines materialized from a LinePatternEntry that
  # carries dimensions (dimensions PR7); VAT/tax lines stay untagged.
  dimensions: NotRequired[dict[str, str]]
  # Set on the lines materialized from a business-type LinePatternEntry: the
  # lines an explicit categorize bag tags (buildTransactionEntryLines). VAT,
  # tax and rounding lines never carry it.
  business_line: NotRequired[bool]


# Categorization template source
type CategorizationTemplateSource = Literal["sie_import", "user_approved", "sni_default", "auto_learned", "ai_corrected"]


# Multi-line booking pattern entry
class LinePatternEntry(TypedDict):
  account: str
  type: Literal["business", "vat", "tax"]
  side: Literal["debit", "credit"]
  ratio: NotRequired[Decimal]  # proportion of NON-VAT amount (business + tax ratios sum to ~1.0)
  vat_rate: NotRequired[Decimal]  # applied to FULL amount via rate/(1+rate) (vat type only)
  # Dimensions bag ({sie_dim_no: code}) learned from the source vouchers'
  # lines; applied to the materialized line on booking (dimensions PR7).
  # Only preserved by learning when every occurrence agrees.
  dimensions: NotRequired[dict[str, str]]


# Per-tenant counterparty-based categorization template
class CategorizationTemplate(TypedDict):
  id: str
  # Pre-multi-tenant relic: nullable since 20260711100000 and never written
  # by the learning path anymore. Scoping is company_id.
  user_id: str | None
  company_id: str
  counterparty_name: str
  counterparty_aliases: list[str]
  debit_account: str
  credit_account: str
  vat_treatment: TemplateVatTreatment | None
  vat_account: str | None
  category: TransactionCategory | None
  line_pattern: list[LinePatternEntry] | None
  # Bag {sie_dim_no: code} learned from the latest tagged booking; applied to
  # the business line on the legacy single-line template path (line_pattern
  # entries carry their own bags on the multi-line path).
  default_dimensions: NotRequired[dict[str, str]]
  occurrence_count: int
  confidence: Decimal
  last_seen_date: str | None
  source: CategorizationTemplateSource
  is_active: bool
  # Rules ladder (migration 20260907120000): mode is kept in step with
  # is_active by a trigger; corrections counts changed proposals.
  mode: Literal["proposed", "propose", "auto", "paused"]
  corrections: int
  paused_at: str | None
  # A person set the rule to ask for a review on every booking (migration
  # 20261030131517): the row's one click and the Inkorg's open the review.
  always_review: NotRequired[bool]
  # How many times what the rule books has changed, from 1 (migration
  # 20261128110000, raised by a trigger only). Absent before it ran.
  version: NotRequired[int]
  created_at: str
  updated_at: str


# Booking template library categories
type BookingTemplateCategory = Literal["eu_trade", "tax_account", "private_transfer", "salary", "representation", "year_end", "vat", "financial", "other"]


# Booking template library line
class BookingTemplateLibraryLine(TypedDict):
  account: str
  label: str
  side: Literal["debit", "credit"]
  type: Literal["business", "vat", "settlement"]
  ratio: NotRequired[Decimal]
  vat_rate: NotRequired[Decimal]
  # SIE dimension map on cost/revenue lines only, e.g. {"1":"KS01","6":"P001"}.
  dimensions: NotRequired[dict[str, str]]


# Booking template library entry (system, team, or company-scoped)
class BookingTemplateLibrary(TypedDict):
  id: str
  company_id: str | None
  team_id: str | None
  created_by: str | None
  name: str
  description: str
  category: BookingTemplateCategory
  entity_type: Literal["all"] | EntityType
  lines: list[BookingTemplateLibraryLine]
  is_system: bool
  is_active: bool
  created_at: str
  updated_at: str


# Report types
class TrialBalanceRow(TypedDict):
  account_number: str
  account_name: str
  account_class: int
  opening_debit: Decimal
  opening_credit: Decimal
  period_debit: Decimal
  period_credit: Decimal
  closing_debit: Decimal
  closing_credit: Decimal


class IncomeStatementSectionRow(TypedDict):
  account_number: str
  account_name: str
  amount: Decimal


class IncomeStatementSection(TypedDict):
  title: str
  rows: list[IncomeStatementSectionRow]
  subtotal: Decimal


class IncomeStatementReportDefinitions(TypedDict):
  accounts: str
  definition: str


class IncomeStatementReportPeriod(TypedDict):
  start: str
  end: str


class IncomeStatementReport(TypedDict):
  revenue_sections: list[IncomeStatementSection]
  total_revenue: Decimal
  expense_sections: list[IncomeStatementSection]
  total_expenses: Decimal
  financial_sections: list[IncomeStatementSection]
  total_financial: Decimal
  net_result: Decimal
  # The statutory lines below are always set by buildIncomeStatementFromRows,
  # the one builder. Optional so report fixtures and hand-built reports
  # elsewhere need not carry them: no consumer computes with them.
  #
  # Nettoomsättning, BAS 3000-3799, before bokslut entries like every figure
  # here (definitions.basis). See lib/reports/income-definitions.ts.
  nettoomsattning: NotRequired[Decimal]
  # BAS 3800-3899.
  aktiverat_arbete: NotRequired[Decimal]
  # BAS 3900-3999.
  ovriga_rorelseintakter: NotRequired[Decimal]
  # Operating result before finansiella poster: total_revenue - total_expenses.
  rorelseresultat: NotRequired[Decimal]
  # Which accounts each figure sums, returned so callers never guess.
  definitions: NotRequired[dict[str, IncomeStatementReportDefinitions]]
  period: IncomeStatementReportPeriod


class BalanceSheetSectionRow(TypedDict):
  account_number: str
  account_name: str
  amount: Decimal


class BalanceSheetSection(TypedDict):
  title: str
  rows: list[BalanceSheetSectionRow]
  subtotal: Decimal


# A non-latest fiscal year whose P&L (class 3-8) does not net to zero: its
# result was never booked into equity (omföring av årets resultat saknas).
# The next derived opening balance carries it on the form's closing account
# (prior_opening_balance_lines), so it no longer shows as a balance-sheet
# differens; the SIE import names these years.
class UntransferredResult(TypedDict):
  fiscal_period_id: str
  period_name: str
  # Class 3-8 net (credit-positive = profit), rounded to öre.
  pl_net: Decimal


# Server-built explanation for an unbalanced balance report. The message is
# Swedish (user-facing domain messages are Swedish).
class BalanceImbalanceDiagnosis(TypedDict):
  differens: Decimal
  message: str


class BalanceSheetReportPeriod(TypedDict):
  start: str
  end: str


class BalanceSheetReport(TypedDict):
  asset_sections: list[BalanceSheetSection]
  total_assets: Decimal
  equity_liability_sections: list[BalanceSheetSection]
  total_equity_liabilities: Decimal
  period: BalanceSheetReportPeriod
  # Present only when the report does not balance.
  imbalance_diagnosis: NotRequired[BalanceImbalanceDiagnosis]


# Highest POSTED voucher number per series inside a reported window.
#
# Reconciliation aid, not statutory (BFL does not require it). Deliberately the
# last posted number, not `voucher_sequences.last_number`: the sequence counter
# is an allocation high-water mark that can sit ahead of the books.
class LatestVoucherPerSeries(TypedDict):
  series: str
  last_number: int


# The budget a report compares with (accounted#134). `applied` is false when
# the window cuts a month: a budget is kept per whole month, so the report
# then shows no budget figures rather than wrong ones.
class ReportBudget(TypedDict):
  budget_id: str
  name: str
  is_default: bool
  applied: bool
  # 'YYYY-MM': the months the budget figures cover; null when not applied.
  from_month: str | None
  to_month: str | None


# Budget against actual for one row: budget in the report's sign, deviation
# = actual - budget (positive is a better result), deviation_percent =
# deviation / |budget| in percent, null without a budget.
class BudgetComparison(TypedDict):
  budget: Decimal
  deviation: Decimal
  deviation_percent: Decimal | None


class ResultatrapportRow(TypedDict):
  account_number: str
  account_name: str
  current_period: Decimal
  prior_period: Decimal
  # Set when the report has an applied budget.
  budget: NotRequired[BudgetComparison]


# One block of class 8 in the resultatrapport, as the resultaträkning's
# uppställningsform splits it (src/lib/reports/class-8-groups.ts).
class ResultatrapportSubgroup(TypedDict):
  key: Class8GroupKey
  label: str
  total_label: str
  # Counted in Resultat efter finansiella poster, which follows the last such block.
  above_result_after_financial: bool
  rows: list[ResultatrapportRow]
  subtotal_current: Decimal
  subtotal_prior: Decimal
  subtotal_budget: NotRequired[BudgetComparison]


ResultatrapportGroup = TypedDict(
  "ResultatrapportGroup",
  {
    "class": int,
    "class_label": str,
    # Every row of the class, class 8's included.
    "rows": list[ResultatrapportRow],
    "subtotal_current": Decimal,
    "subtotal_prior": Decimal,
    "subtotal_budget": NotRequired[BudgetComparison],
    # Class 8 only: its rows again, in the uppställningsform's blocks, each with its sum.
    "subgroups": NotRequired[list[ResultatrapportSubgroup]],
  },
)


class ResultatrapportReportPeriod(TypedDict):
  start: str
  end: str


class ResultatrapportReportPriorPeriod(TypedDict):
  start: str
  end: str


# Resultat efter finansiella poster: classes 3-7 and the class-8 blocks
# above that line.
class ResultatrapportReportResultAfterFinancial(TypedDict):
  label: str
  current: Decimal
  prior: Decimal
  budget: NotRequired[BudgetComparison]


class ResultatrapportReport(TypedDict):
  groups: list[ResultatrapportGroup]
  # Omitted when class 8 has no block above Resultat efter finansiella poster.
  result_after_financial: NotRequired[ResultatrapportReportResultAfterFinancial]
  net_result_current: Decimal
  net_result_prior: Decimal
  period: ResultatrapportReportPeriod
  prior_period: ResultatrapportReportPriorPeriod | None
  # Omitted when the window holds no posted vouchers, or the report is dimension-filtered.
  latest_vouchers: NotRequired[list[LatestVoucherPerSeries]]
  # The budget asked for (budget_id); its figures sit on the rows when applied.
  budget: NotRequired[ReportBudget]
  net_result_budget: NotRequired[BudgetComparison]


# Resultat per projekt/kostnadsställe: value-as-column P&L matrix over one
# SIE dimension. `code: null` marks the "(Utan dimension)" residual bucket,
# which is computed as Totalt − tagged columns so every row sums exactly to
# its resultatrapport counterpart.
class DimensionPnlColumn(TypedDict):
  code: str | None
  name: str | None


class DimensionPnlRow(TypedDict):
  account_number: str
  account_name: str
  values: list[Decimal]
  total: Decimal
  # With an applied budget: the budget per column and in total, report sign.
  budget_values: NotRequired[list[Decimal]]
  budget_total: NotRequired[Decimal]


DimensionPnlGroup = TypedDict(
  "DimensionPnlGroup",
  {
    "class": int,
    "class_label": str,
    "rows": list[DimensionPnlRow],
    "subtotals": list[Decimal],
    "subtotal_total": Decimal,
    "budget_subtotals": NotRequired[list[Decimal]],
    "budget_subtotal_total": NotRequired[Decimal],
  },
)


class DimensionPnlReportDimension(TypedDict):
  sie_dim_no: str
  name: str


class DimensionPnlReportPeriod(TypedDict):
  start: str
  end: str


class DimensionPnlReport(TypedDict):
  dimension: DimensionPnlReportDimension
  columns: list[DimensionPnlColumn]
  groups: list[DimensionPnlGroup]
  net_per_column: list[Decimal]
  net_total: Decimal
  period: DimensionPnlReportPeriod
  budget: NotRequired[ReportBudget]
  budget_net_per_column: NotRequired[list[Decimal]]
  budget_net_total: NotRequired[Decimal]


# Resultat across two dimensions (accounted#133): dimension A's values as
# rows, dimension B's as columns, one amount per cell for the measure (the
# result, or the accounts of a range). `code: null` is the "(Utan
# dimension)" row or column; the untagged x untagged cell is the remainder of
# the resultatrapport, so the cells sum exactly to `total`.
class DimensionCrossValue(TypedDict):
  code: str | None
  name: str | None


class DimensionCrossReportDimension(TypedDict):
  sie_dim_no: str
  name: str


DimensionCrossReportAccounts = TypedDict("DimensionCrossReportAccounts", {"from": str, "to": str})


class DimensionCrossReportPeriod(TypedDict):
  start: str
  end: str


class DimensionCrossReport(TypedDict):
  dim_a: DimensionCrossReportDimension
  dim_b: DimensionCrossReportDimension
  # The accounts summed, inclusive; 3000-8999 is the whole result.
  accounts: DimensionCrossReportAccounts
  rows: list[DimensionCrossValue]
  columns: list[DimensionCrossValue]
  # cells[row][column], credit minus debit, as in the resultatrapport.
  cells: list[list[Decimal]]
  row_totals: list[Decimal]
  column_totals: list[Decimal]
  # The resultatrapport for the same window and accounts.
  total: Decimal
  period: DimensionCrossReportPeriod


# One line behind a cell of the dimension cross report.
class DimensionCrossLine(TypedDict):
  line_id: str
  journal_entry_id: str
  entry_date: str
  voucher_series: str | None
  voucher_number: int
  description: str | None
  line_description: str | None
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  dimensions: dict[str, Any]


class DimensionCrossLinesPageNext(TypedDict):
  after_date: str
  after_voucher: int
  after_line: str


class DimensionCrossLinesPage(TypedDict):
  lines: list[DimensionCrossLine]
  has_more: bool
  # The cursor for the next page (the last line's), null on the last page.
  next: DimensionCrossLinesPageNext | None


class BalansrapportRow(TypedDict):
  account_number: str
  account_name: str
  # Ingående balans: the balance on the fiscal year's first day (the year's IB).
  year_ib: Decimal
  # Ingående saldo: the balance when the chosen range starts, the year's IB
  # plus everything before the range. Equals year_ib for a range that starts
  # on the year's first day.
  ib: Decimal
  ub: Decimal
  # ub - ib: the movement within the range.
  period_change: Decimal


# A balance-sheet heading in the Balansrapport (Anläggningstillgångar,
# Kortfristiga skulder, ...). A heading holds either account rows or
# subsections, never both; its subtotals are the sum of what it holds.
class BalansrapportSection(TypedDict):
  # K2 section key (lib/bokslut/ixbrl/k2-mapper.ts K2_BR_LAYOUT), or 'unclassified'.
  key: str
  label: str
  # "Summa <label>", the line under the section.
  total_label: str
  # What to do about the section's accounts; set only on 'unclassified'.
  note: NotRequired[str]
  rows: list[BalansrapportRow]
  sections: list["BalansrapportSection"]
  subtotal_year_ib: Decimal
  subtotal_ib: Decimal
  subtotal_change: Decimal
  subtotal_ub: Decimal


BalansrapportGroup = TypedDict(
  "BalansrapportGroup",
  {
    "class": int,
    "class_label": str,
    # Every account of the class, under its ÅRL heading.
    "sections": list[BalansrapportSection],
    "subtotal_year_ib": Decimal,
    "subtotal_ib": Decimal,
    "subtotal_change": Decimal,
    "subtotal_ub": Decimal,
  },
)


class BalansrapportReportPeriod(TypedDict):
  start: str
  end: str


class BalansrapportReport(TypedDict):
  groups: list[BalansrapportGroup]
  total_assets_ub: Decimal
  total_equity_liabilities_ub: Decimal
  # The running-year result from the result accounts (0 after year-end close).
  beraknat_resultat: Decimal
  # total_assets_ub + total_equity_liabilities_ub - beraknat_resultat: 0 when
  # the saldobalans balances, otherwise the opening balance's imbalance
  # (usually an earlier year's result never moved to equity).
  differens: Decimal
  is_balanced: bool
  period: BalansrapportReportPeriod
  # Present only when the underlying trial balance does not balance.
  imbalance_diagnosis: NotRequired[BalanceImbalanceDiagnosis]
  # Omitted when the window holds no posted vouchers.
  latest_vouchers: NotRequired[list[LatestVoucherPerSeries]]


class SIEExportOptions(TypedDict):
  fiscal_period_id: str
  company_name: str
  org_number: str | None
  program_name: NotRequired[str]
  # When true, omit year-end closing verifikat (source_type = 'year_end',
  # and a resultatavslut booked in a previous system or by hand: the
  # 'exclude-all-year-end' set) from #VER and from #RES/#UB calculations.
  # Use when handing the file to systems (e.g. eDeklarera) that do their
  # own closing: including a closing entry would zero out the P&L accounts.
  exclude_year_end_closing: NotRequired[bool]


# Input types for creating entries
class BankBookingContext(TypedDict):
  transaction_id: str
  cash_account_id: str | None
  # Explicit sibling move, committed atomically with the voucher.
  target_cash_account_id: NotRequired[str]
  settlement_account: str
  date: str
  amount: Decimal
  currency: str


class CreateJournalEntryInput(TypedDict):
  fiscal_period_id: str
  entry_date: str
  description: str
  source_type: JournalEntrySourceType
  source_id: NotRequired[str]
  voucher_series: NotRequired[str]
  notes: NotRequired[str]
  # Bank-source state used to build the lines, revalidated before posting.
  bank_booking_context: NotRequired[list[BankBookingContext]]
  lines: list["CreateJournalEntryLineInput"]


class CreateJournalEntryLineInput(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: NotRequired[str]
  currency: NotRequired[str]
  amount_in_currency: NotRequired[Decimal]
  exchange_rate: NotRequired[Decimal]
  tax_code: NotRequired[str]
  # SIE dimension map {sie_dim_no: object_code}. Wins per key over the
  # deprecated cost_center/project aliases (normalizeLineDimensions).
  dimensions: NotRequired[dict[str, str]]
  # @deprecated alias for dimensions['1']: kept for API/MCP compatibility
  cost_center: NotRequired[str]
  # @deprecated alias for dimensions['6']: kept for API/MCP compatibility
  project: NotRequired[str]


# ── Pending Operations ────────────────────────────────────────
# The operation types are the keys of the risk-tier table, the one hand-kept
# list (lib/pending-operations/risk-tiers.ts), re-exported here as the TS does.
type PendingOperationStatus = Literal["pending", "committing", "committed", "rejected", "failed_partial", "unknown"]


# 'agent_chat' = the in-app AI chat (DB CHECK widened in migration
# 20260519090000_actor_type_agent_chat). 'service_account' = a service
# account's key (20261016120100). 'system' = a suggestion a detector staged
# on its own (lib/suggestions, 20261016200200), labelled 'Accounted'.
type PendingOperationActorType = Literal["user", "api_key", "mcp_oauth", "cron", "agent_chat", "service_account", "system"]


type PendingOperationRiskLevel = Literal["low", "medium", "high"]


class PendingOperationAgentMetadataSkillRetrieval(TypedDict):
  slug: str
  retrieved_at: str
  body_hash: NotRequired[str]
  version: NotRequired[int]


class PendingOperationAgentMetadata(TypedDict):
  skills_loaded: NotRequired[list[str]]
  skill_retrievals: NotRequired[list[PendingOperationAgentMetadataSkillRetrieval]]
  skills_provenance: NotRequired[Literal["no_session", "unavailable", "recent_session", "recent_session_truncated"]]
  conversation_id: NotRequired[str]
  intent_id: NotRequired[str]
  model: NotRequired[str]
  model_version: NotRequired[str]
  prompt_hash: NotRequired[str]
  atoms_loaded: NotRequired[list[str]]
  approved_by_user_id: NotRequired[str]


# What a person said was wrong (lib/pending-operations/rejection-categories.ts).
type PendingOperationRejectionCategory = Literal["wrong_category", "wrong_amount", "duplicate", "wrong_period", "other"]


# A rejection nobody made: expired unanswered, replaced or handled another way, or failed at approval.
type PendingOperationSystemRejectionCategory = Literal["expired", "superseded", "failed"]


class PendingOperation(TypedDict):
  id: str
  user_id: str
  company_id: str
  operation_type: PendingOperationType
  status: PendingOperationStatus
  title: str
  params: dict[str, Any]
  preview_data: dict[str, Any]
  result_data: dict[str, Any] | None
  # Stream 2 Phase 1: actor model
  actor_type: PendingOperationActorType
  actor_id: str | None
  actor_label: str | None
  risk_level: PendingOperationRiskLevel
  # Stream 2 Phase 3: agent provenance (populated by chat loop, NULL for user-staged)
  agent_metadata: PendingOperationAgentMetadata | None
  # Stream 2 Phase 4: structured rejection so the agent can learn from "no"
  rejection_category: PendingOperationRejectionCategory | PendingOperationSystemRejectionCategory | None
  rejection_reason: str | None
  # Set by accounted_stage_across_companies: every operation staged in one
  # cross-company call shares the id. NULL for every other staging path.
  batch_id: NotRequired[str | None]
  # Why the stager proposes it, as given when staging (migration
  # 20261028210000). Optional: absent on a row read before the column exists.
  agent_reason: NotRequired[str | None]
  # The proposal's number in its company, assigned by the database at insert
  # and never changed (migration 20261117192101). Absent on a row read before
  # the column exists, null on a proposal decided before it: read it through
  # operationNumberOf (lib/pending-operations/operation-number.ts).
  operation_number: NotRequired[int | None]
  created_at: str
  resolved_at: str | None
  updated_at: str


# Onboarding progress for new user checklist
class OnboardingProgress(TypedDict):
  hasCustomers: bool
  hasInvoices: bool
  hasBankConnected: bool
  hasSIEImport: bool
  # True when the active user has a stored Skatteverket OAuth token.
  hasSkatteverketConnected: bool
  # True when the company has ever received an item in the document inbox.
  hasInboxItems: bool


type InitialSetupPath = Literal["migration", "bank", "fresh"]


class InitialSetupState(TypedDict):
  path: InitialSetupPath | None
  completedAt: str | None
  dismissedAt: str | None


# ============================================================
# Calendar & Deadline Types
# ============================================================
# Tax deadline types (Swedish Skatteverket)
type TaxDeadlineType = Literal[
  "moms_monthly",
  "moms_quarterly",
  "moms_yearly",
  "f_skatt",
  "arbetsgivardeklaration",
  "skatteinbetalning",
  "inkomstdeklaration_ef",
  "inkomstdeklaration_ab",
  "inkomstdeklaration_ekonomisk_forening",
  "inkomstdeklaration_ideell_forening",
  "arsredovisning",
  "arsredovisning_ekonomisk_forening",
  "arsstamma",
  "foreningsstamma",
  "forenklat_arsbokslut",
  "periodisk_sammanstallning",
  "kontrolluppgifter",
  "rot_rut_begaran",
  "oss_quarterly",
  "ioss_monthly",
  "intrastat_monthly",
  "punktskatt_monthly",
  "fyllnadsinbetalning",
  "kvarskatt",
]


type TaxAssessmentDecisionType = Literal["final", "reassessment"]


class TaxAssessmentNoticeFiscalPeriod(TypedDict):
  """Pick<FiscalPeriod, 'id' | 'name' | 'period_start' | 'period_end'>."""

  id: str
  name: str
  period_start: str
  period_end: str


class TaxAssessmentNotice(TypedDict):
  id: str
  company_id: str
  user_id: str | None
  fiscal_period_id: str
  decision_type: TaxAssessmentDecisionType
  decision_date: str
  payment_due_date: str
  archived_at: str | None
  created_at: str
  updated_at: str
  fiscal_period: NotRequired[TaxAssessmentNoticeFiscalPeriod]


# Deadline status workflow
type DeadlineStatus = Literal[
  "upcoming",  # More than 14 days away
  "action_needed",  # Within 14 days, needs attention
  "in_progress",  # User is working on it
  "submitted",  # Submitted to Skatteverket
  "confirmed",  # Confirmed/acknowledged
  "overdue",  # Past due date without submission
]


# Deadline source
type DeadlineSource = Literal["system", "user"]


# Deadline types
type DeadlineType = Literal["delivery", "invoicing", "report", "tax", "other"]


type DeadlinePriority = Literal["critical", "important", "normal"]


class DeadlineSourceDocument(TypedDict):
  file_name: str


# Deadline record
class Deadline(TypedDict):
  id: str
  user_id: str
  company_id: str
  title: str
  due_date: str
  due_time: str | None
  deadline_type: DeadlineType
  priority: DeadlinePriority
  is_completed: bool
  completed_at: str | None
  customer_id: str | None
  is_auto_generated: bool
  notes: str | None
  created_at: str
  updated_at: str
  # Tax deadline fields
  tax_deadline_type: TaxDeadlineType | None
  tax_period: str | None
  source: DeadlineSource
  reminder_offsets: list[int] | None
  status: DeadlineStatus
  status_changed_at: str
  # Durable opt-out for system deadlines: hidden everywhere, never
  # recreated by the generator or the backfill cron.
  dismissed_at: str | None
  linked_report_type: str | None
  linked_report_period: dict[str, Any] | None
  tax_assessment_notice_id: str | None
  # Arkiv: set on deadlines derived from a document (an agreement's notice
  # or end date); source_key is the idempotency key of the derivation.
  source_document_id: str | None
  source_key: str | None
  # Relations
  customer: NotRequired[Customer]
  source_document: NotRequired[DeadlineSourceDocument | None]


# ============================================================
# Calendar Feed Types (ICS)
# ============================================================
# Calendar feed for Apple Calendar / Google Calendar sync
class CalendarFeed(TypedDict):
  id: str
  user_id: str
  company_id: str
  feed_token: str
  is_active: bool
  include_tax_deadlines: bool
  include_invoices: bool
  last_accessed_at: str | None
  access_count: int
  created_at: str
  updated_at: str


# ============================================================
# Invoice Inbox Types
# ============================================================
# 'processing' is the staged-upload in-flight state: the row exists (instant
# receipt ack) but AI extraction has not landed yet; extracted_data is NULL
# until the deferred worker (or the sweep cron) flips it to 'received'.
type InboxItemStatus = Literal["received", "processing", "error"]


type InboxItemSource = Literal["email", "upload", "whatsapp", "mail_hunt", "peppol"]


# active: the company's address. previous: an earlier address a rename kept,
# still receiving (rename_company_inbox). deprecated: retired, the webhook
# answers 410 (rotate_company_inbox). blocked: refused.
type CompanyInboxStatus = Literal["active", "previous", "deprecated", "blocked"]


class CompanyInbox(TypedDict):
  id: str
  company_id: str
  local_part: str
  status: CompanyInboxStatus
  slug_seed: str
  created_at: str
  updated_at: str
  deprecated_at: str | None


type CompanySendingDomainStatus = Literal["pending", "verified", "failed"]


# A DNS record the user must publish to verify their custom sending domain
# (verbatim from the Resend domains API).
class SendingDomainDnsRecord(TypedDict):
  record: str
  name: str
  value: str
  type: str
  ttl: str
  status: str
  priority: NotRequired[int]


# Opt-in per-company sender identity for invoice email. Only a row with
# status = 'verified' AND enabled = true changes the From header; everything
# else falls back to the platform sender.
class CompanySendingDomain(TypedDict):
  id: str
  company_id: str
  domain: str
  status: CompanySendingDomainStatus
  sender_local_part: str
  sender_name: str | None
  enabled: bool
  resend_domain_id: str | None
  dns_records: list[SendingDomainDnsRecord] | None
  verified_at: str | None
  last_checked_at: str | None
  created_at: str
  updated_at: str


class InvoiceInboxItem(TypedDict):
  id: str
  user_id: str
  company_id: str
  status: InboxItemStatus
  source: InboxItemSource
  email_from: str | None
  email_subject: str | None
  email_received_at: str | None
  email_body_text: str | None
  resend_email_id: str | None
  resend_attachment_id: str | None
  # Declared kind: the +lev / +ver plus-address tag (migration 20260901210000),
  # the type Arkiv queued it as, or a person's type in Dokument. Wins over
  # extracted_data.documentKind in the inbox UI.
  kind_hint: NotRequired[Literal["supplier_invoice", "receipt"] | None]
  document_id: str | None
  extracted_data: dict[str, Any] | None
  matched_supplier_id: str | None
  created_supplier_invoice_id: str | None
  matched_transaction_id: str | None
  created_journal_entry_id: str | None
  error_message: str | None
  raw_email_payload: dict[str, Any] | None
  # WhatsApp channel (migration 20260802092000). whatsapp_message_id links
  # back to the delivering chat message; channel_context holds verified
  # human answers from the chat (kept OUT of extracted_data on purpose:
  # retry-extraction overwrites that container wholesale).
  whatsapp_message_id: NotRequired[str | None]
  channel_context: NotRequired["InboxChannelContext | None"]
  # Audit chain (processing_history correlation)
  correlation_id: str | None
  # Match on arrival (migration 20261017010000): the bank row the item looks
  # already paid by, a proposal and never a link (lib/documents/inbox-bank-match.ts).
  bank_match_transaction_id: NotRequired[str | None]
  bank_match_basis: NotRequired[Literal["rule_ocr_reference", "rule_counterparty", "rule_amount_date"] | None]
  bank_match_evidence_level: NotRequired[Literal["exakt", "stark", "trolig"] | None]
  bank_match_checked_at: NotRequired[str | None]
  bank_match_source_key: NotRequired[str | None]
  created_at: str
  updated_at: str
  # Relations (populated when fetched)
  document: NotRequired["DocumentAttachment"]
  supplier: NotRequired[Supplier]
  supplier_invoice: NotRequired[SupplierInvoice]


class InboxChannelContextRepresentationParticipant(TypedDict):
  name: str
  company: str | None


class InboxChannelContextRepresentation(TypedDict):
  participants: list[InboxChannelContextRepresentationParticipant]
  purpose: str | None
  event_date: str | None
  raw_answer: str
  answered_at: str
  # True when the user answered `nej` (or the LLM read a denial): the
  # receipt is NOT representation and the question is settled.
  denied: NotRequired[bool]


class InboxChannelContextContextAnswer(TypedDict):
  raw_answer: str
  answered_at: str


class InboxChannelContextQuality(TypedDict):
  resend_requested_at: str
  resent: NotRequired[bool]
  # Set on the OLD item when a re-sent, sharper file created a fresh item
  # (WORM archive + anchored-doc invariant forbid swapping the document
  # out from under the original).
  superseded: NotRequired[bool]


class InboxChannelContextPendingQuestion(TypedDict):
  type: Literal["representation", "context", "resend"]
  asked_at: str
  status: Literal["open", "answered", "moved_to_app"]


# Chat-sourced context attached to an inbox item. `raw_answer` + timestamps
# double as the Skatteverket representation documentation trail.
class InboxChannelContext(TypedDict):
  # Which intake wrote this. 'mail_hunt' rows carry the mail_* fields below;
  # everything else on this type belongs to the WhatsApp branch and is absent
  # on them. Absent on a row whose only context is intake_source (an item
  # Arkiv queued, an MCP upload).
  channel: NotRequired[Literal["whatsapp", "mail_hunt", "peppol", "partner_api"]]
  # The canonical door (lib/intake/sources.ts), stamped by a writer that knows
  # it when the source column cannot say: Arkiv queueing a document that came
  # in through another door, the MCP upload tools, a partner delivery
  # (POST /api/v1/companies/{id}/inbox-items is source 'upload' with
  # intake_source 'partner_api'). Readers resolve it with
  # intakeSourceForInboxItem, which falls back to the legacy columns.
  intake_source: NotRequired[IntakeSourceId]
  # Partner delivery: the name of the API key that delivered it.
  partner_key_label: NotRequired[str | None]
  # Partner delivery: the partner's own id for it (external_ref).
  external_ref: NotRequired[str | None]
  # Set by lib/invoices/peppol-inbox-delivery.ts: provenance of a received e-invoice.
  peppol_provider: NotRequired[str | None]
  # The provider's id for the received document (Qvalia integrationId).
  peppol_document_id: NotRequired[str | None]
  peppol_document_type: NotRequired[Literal["Invoice", "CreditNote"] | None]
  peppol_sender_endpoint: NotRequired[str | None]
  # Archived exact UBL XML, when the inbox document is a rendering (embedded PDF) instead.
  peppol_xml_document_id: NotRequired[str | None]
  # Set by lib/stripe/billing-invoice-inbox.ts: Accounted's own paid subscription invoice, by Stripe's id and number.
  stripe_invoice_id: NotRequired[str | None]
  stripe_invoice_number: NotRequired[str | None]
  # Set by lib/receipt-hunt/ingest.ts: which mailbox the receipt came out of.
  mail_mailbox: NotRequired[str | None]
  mail_provider: NotRequired[Literal["gmail", "microsoft"] | None]
  mail_subject: NotRequired[str | None]
  mail_from: NotRequired[str | None]
  mail_received_at: NotRequired[str | None]
  caption: NotRequired[str | None]
  company_selected_via: NotRequired[Literal["button", "list", "numbered", "pin", "default", "single"]]
  representation: NotRequired[InboxChannelContextRepresentation]
  user_note: NotRequired[str | None]
  # What the user actually typed when answering a context question, kept
  # next to the LLM paraphrase in user_note. The paraphrase is what renders;
  # this is the durable human answer, mirroring the representation branch
  # (whatsapp_messages.body_text is purged at 90 days, so it is no trail).
  context_answer: NotRequired[InboxChannelContextContextAnswer]
  quality: NotRequired[InboxChannelContextQuality]
  pending_question: NotRequired[InboxChannelContextPendingQuestion]


# ============================================================
# WhatsApp Channel Types (migrations 20260802090000/091000)
# ============================================================
class WhatsAppPhoneLink(TypedDict):
  id: str
  user_id: str
  phone_hash: str
  phone_enc: str
  phone_masked: str
  wa_profile_name: str | None
  default_company_id: str | None
  last_company_id: str | None
  verified_at: str
  revoked_at: str | None
  muted_at: str | None
  last_message_at: str | None
  created_at: str
  updated_at: str


type WhatsAppConversationState = Literal["idle", "awaiting_company", "awaiting_representation", "awaiting_context", "awaiting_resend"]


class WhatsAppConversation(TypedDict):
  id: str
  phone_link_id: str
  state: WhatsAppConversationState
  context: dict[str, Any]
  company_id: str | None
  service_window_expires_at: str | None
  debounce_until: str | None
  pending_ack: bool
  last_inbound_at: str | None
  last_outbound_at: str | None
  created_at: str
  updated_at: str


type WhatsAppMessageProcessingStatus = Literal["received", "processing", "done", "skipped", "error"]


class WhatsAppMessage(TypedDict):
  id: str
  direction: Literal["inbound", "outbound"]
  wamid: str | None
  sender_phone_hash: str | None
  phone_link_id: str | None
  conversation_id: str | None
  message_type: str
  body_text: str | None
  media_id: str | None
  media_mime: str | None
  media_sha256: str | None
  media_filename: str | None
  raw_payload: dict[str, Any] | None
  processing_status: WhatsAppMessageProcessingStatus
  attempts: int
  error_message: str | None
  inbox_item_id: str | None
  delivery_status: str | None
  correlation_id: str | None
  # When a combined burst ack (M4/M5) covered this ingested row.
  # NULL = not yet acked (the burst winner's work queue).
  acked_at: str | None
  created_at: str
  updated_at: str


# ============================================================
# Receipt Types
# ============================================================
# Receipt extraction status
type ReceiptStatus = Literal["pending", "processing", "extracted", "confirmed", "error"]


# Receipt record
class Receipt(TypedDict):
  id: str
  user_id: str
  company_id: str
  # Image storage
  image_url: str
  image_thumbnail_url: str | None
  # Extraction status
  status: ReceiptStatus
  extraction_confidence: Decimal | None
  # Extracted header data
  merchant_name: str | None
  merchant_org_number: str | None
  merchant_vat_number: str | None
  receipt_date: str | None
  receipt_time: str | None
  total_amount: Decimal | None
  currency: str
  vat_amount: Decimal | None
  # Special flags
  is_restaurant: bool
  is_systembolaget: bool
  is_foreign_merchant: bool
  # Restaurant representation data
  representation_persons: int | None
  representation_purpose: str | None
  representation_business_connection: str | None
  # Source tracking (for email-originated receipts)
  source: Literal["upload", "camera", "email"]
  email_from: str | None
  # Transaction matching
  matched_transaction_id: str | None
  match_confidence: Decimal | None
  # Raw extraction data
  raw_extraction: "ReceiptExtractionResult | None"
  created_at: str
  updated_at: str
  # Relations (populated when fetched)
  line_items: NotRequired[list["ReceiptLineItem"]]
  matched_transaction: NotRequired[Transaction]


# Receipt line item record
class ReceiptLineItem(TypedDict):
  id: str
  receipt_id: str
  # Extracted data
  description: str
  quantity: Decimal
  unit_price: Decimal | None
  line_total: Decimal
  vat_rate: Decimal | None
  vat_amount: Decimal | None
  # Classification
  is_business: bool | None
  category: TransactionCategory | None
  bas_account: str | None
  # Confidence
  extraction_confidence: Decimal | None
  suggested_category: str | None
  sort_order: int
  created_at: str


class ReceiptExtractionResultMerchant(TypedDict):
  name: str | None
  orgNumber: str | None
  vatNumber: str | None
  isForeign: bool


class ReceiptExtractionResultReceipt(TypedDict):
  date: str | None
  time: str | None
  currency: str


class ReceiptExtractionResultTotals(TypedDict):
  subtotal: Decimal | None
  vatAmount: Decimal | None
  total: Decimal | None


class ReceiptExtractionResultFlags(TypedDict):
  isRestaurant: bool
  isSystembolaget: bool
  isForeignMerchant: bool


# AI extraction result from Claude Vision
class ReceiptExtractionResult(TypedDict):
  merchant: ReceiptExtractionResultMerchant
  receipt: ReceiptExtractionResultReceipt
  lineItems: list["ExtractedLineItem"]
  totals: ReceiptExtractionResultTotals
  flags: ReceiptExtractionResultFlags
  confidence: Decimal
  suggestedTemplateId: NotRequired[str]


# Extracted line item from AI
class ExtractedLineItem(TypedDict):
  description: str
  quantity: Decimal
  unitPrice: Decimal | None
  lineTotal: Decimal
  vatRate: Decimal | None
  suggestedCategory: str | None
  suggestedTemplateId: NotRequired[str]
  confidence: NotRequired[Decimal]


# ============================================================
# VAT Declaration Types (Momsdeklaration)
# ============================================================
# VAT period type
type VatPeriodType = MomsPeriod


# VAT declaration rutor (boxes) according to SKV 4700
# Complete set of all 30 boxes in the momsdeklaration form.
class VatDeclarationRutor(TypedDict):
  # Momspliktig försäljning (taxable sales basis, all rates combined)
  ruta05: Decimal  # Momspliktig försäljning (excl. ruta 06, 07, 08)
  ruta06: Decimal  # Momspliktiga uttag (always 0 for most users)
  ruta07: Decimal  # Vinstmarginalbeskattning (always 0 for most users)
  ruta08: Decimal  # Hyresinkomster frivillig beskattning (always 0 for most users)
  # Utgående moms (Output VAT per rate)
  ruta10: Decimal  # Utgående moms 25%
  ruta11: Decimal  # Utgående moms 12%
  ruta12: Decimal  # Utgående moms 6%
  # Inköp vid omvänd skattskyldighet (reverse charge purchase bases)
  ruta20: Decimal  # Inköp av varor från annat EU-land
  ruta21: Decimal  # Inköp av tjänster från annat EU-land
  ruta22: Decimal  # Inköp av tjänster från land utanför EU
  ruta23: Decimal  # Inköp av varor i Sverige (construction reverse charge goods)
  ruta24: Decimal  # Övriga inköp av tjänster i Sverige (domestic reverse charge)
  # Utgående moms omvänd skattskyldighet (self-assessed output VAT on reverse charge)
  ruta30: Decimal  # Utgående moms 25% omvänd skattskyldighet
  ruta31: Decimal  # Utgående moms 12% omvänd skattskyldighet
  ruta32: Decimal  # Utgående moms 6% omvänd skattskyldighet
  # EU och export försäljning
  ruta35: Decimal  # Varuförsäljning till annat EU-land
  ruta36: Decimal  # Varuförsäljning utanför EU (export)
  ruta37: Decimal  # Mellanmans inköp vid trepartshandel
  ruta38: Decimal  # Mellanmans försäljning vid trepartshandel
  ruta39: Decimal  # Försäljning av tjänster till annat EU-land (reverse charge)
  ruta40: Decimal  # Övrig försäljning av tjänster utomlands
  ruta41: Decimal  # Försäljning med omvänd skattskyldighet (Sverige)
  ruta42: Decimal  # Övrig momsfri försäljning m.m.
  # Ingående moms (Input VAT)
  ruta48: Decimal  # Ingående moms att dra av
  # Moms att betala eller få tillbaka
  ruta49: Decimal  # Moms att betala (positive) eller återfå (negative)
  # Import (via Tullverket)
  ruta50: Decimal  # Beskattningsunderlag vid import
  ruta60: Decimal  # Utgående moms 25% import
  ruta61: Decimal  # Utgående moms 12% import
  ruta62: Decimal  # Utgående moms 6% import


class KontantmetodCutoffVatFactsIncompleteYearEnd(TypedDict):
  fiscal_period_id: str
  period_end: str


# See VatDeclaration.kontantmetodCutoff.
class KontantmetodCutoffVatFacts(TypedDict):
  # Fiscal years ending inside the VAT period whose cut-off is not complete.
  incompleteYearEnds: list[KontantmetodCutoffVatFactsIncompleteYearEnd]
  # Period ends of legacy cut-offs (with vändning) that have verifikat inside the VAT period.
  legacyCutoffPeriodEnds: list[str]
  # True when the check could not run: never read as "complete".
  unavailable: NotRequired[bool]


# A revenue (class 3) account whose period balance reaches no ruta on the
# momsdeklaration. `amount` is the net credit balance (credit minus debit),
# rounded to öre: negative for a net debit such as a lämnad rabatt.
class VatRevenueAccountWithoutRuta(TypedDict):
  account_number: str
  account_name: str
  amount: Decimal


# A moms account (BAS 2610-2649) whose period balance reaches no ruta on the
# momsdeklaration. `amount` is the balance on the account's own side, rounded
# to öre: credit for utgående moms (2610-2639), debit for ingående (2640-2649).
class VatAccountWithoutRuta(TypedDict):
  account_number: str
  account_name: str
  amount: Decimal


class VatDeclarationPeriod(TypedDict):
  type: VatPeriodType
  year: int
  period: int  # 1-12 for monthly, 1-4 for quarterly, 1 for yearly
  start: str  # YYYY-MM-DD
  end: str  # YYYY-MM-DD


class VatDeclarationRcInputAccountTotals(TypedDict):
  debit: Decimal
  credit: Decimal


class VatDeclarationRcBasisByRate(TypedDict):
  r25: Decimal
  r12: Decimal
  r6: Decimal


class VatDeclarationBreakdownInvoices(TypedDict):
  ruta05: Decimal
  ruta06: Decimal
  ruta07: Decimal
  ruta10: Decimal
  ruta11: Decimal
  ruta12: Decimal
  ruta39: Decimal
  ruta40: Decimal
  # Per-rate base amounts for UI display
  base25: Decimal
  base12: Decimal
  base6: Decimal


class VatDeclarationBreakdownTransactions(TypedDict):
  ruta48: Decimal  # Ingående moms from categorized expenses


class VatDeclarationBreakdownReceipts(TypedDict):
  ruta48: Decimal  # Ingående moms from receipts


class VatDeclarationBreakdownReverseCharge(TypedDict):
  ruta20: Decimal
  ruta21: Decimal
  ruta22: Decimal
  ruta23: Decimal
  ruta24: Decimal
  ruta30: Decimal
  ruta31: Decimal
  ruta32: Decimal


class VatDeclarationBreakdown(TypedDict):
  invoices: VatDeclarationBreakdownInvoices
  transactions: VatDeclarationBreakdownTransactions
  receipts: VatDeclarationBreakdownReceipts
  reverseCharge: VatDeclarationBreakdownReverseCharge


# VAT declaration response
class VatDeclaration(TypedDict):
  period: VatDeclarationPeriod
  rutor: VatDeclarationRutor
  # Period debit/credit totals for the two reverse-charge INPUT VAT accounts,
  # keyed by account number: 2645 (beräknad ingående moms på förvärv från
  # utlandet) and 2647 (ingående moms, omvänd betalningsskyldighet i Sverige).
  #
  # Carried so a caller that reads the declaration over HTTP can hand
  # `runVatDeclarationChecks` its optional per-account totals and get the sharp
  # RC_INPUT_VAT_MISMATCH comparison (rutor 30-32 against 2645/2647) instead of
  # the ruta 48 fallback, which ordinary debiterad ingående moms on 2641 masks.
  # Only this pair travels, not the whole totals map: the check reads nothing
  # else, and the response stays small rather than publishing every VAT account
  # balance in the period.
  #
  # Optional because it crosses a JSON boundary. A client parsing a response
  # from an older deploy must fall back to the ruta 48 form instead of reading
  # absent accounts as zero, which would invert the check into a false alarm.
  # Rebuild the map with `rcInputTotalsFromDeclaration()`
  # (lib/reports/vat-declaration.ts), never by hand.
  rcInputAccountTotals: NotRequired[dict[str, VatDeclarationRcInputAccountTotals]]
  # Net debit balance of the reverse-charge BASIS accounts (44xx/45xx),
  # grouped per momssats: r25/r12/r6. Carried so a caller that reads the
  # declaration over HTTP can hand `withRcBasisGapFindings` its downgrade
  # evidence (lib/reports/vat-filing-gate.ts): rutor 20-24 are partitioned by
  # purchase type, not rate, so the per-rate identity against rutor 30-32 is
  # only computable from these account-level figures.
  #
  # Optional because it crosses a JSON boundary: a client parsing a response
  # from an older deploy must keep the blocking per-voucher behavior rather
  # than fabricate zeros, which would read as "no basis booked at any rate"
  # and block correct periods. Produced by `rcBasisTotalsByRate()`, never by
  # hand.
  rcBasisByRate: NotRequired[VatDeclarationRcBasisByRate]
  # Class 3 accounts with a balance in the period that the declaration puts in
  # no ruta: no momskod, no momssats and no fixed BAS ruta (#3387). Carried so
  # a caller that reads the declaration over HTTP can hand
  # `runVatDeclarationChecks` the input for REVENUE_ACCOUNT_WITHOUT_RUTA.
  # Produced by `revenueAccountsWithoutRuta()` (lib/reports/vat-declaration.ts),
  # never by hand.
  #
  # Optional because it crosses a JSON boundary: absent on a response from an
  # older deploy, and then the check stays silent rather than guessing.
  revenueAccountsWithoutRuta: NotRequired[list[VatRevenueAccountWithoutRuta]]
  # Moms accounts (BAS 2610-2649) with a balance in the period that the
  # declaration puts in no ruta: not in the fixed BAS map and no momsruta of
  # the company's own. Carried so a caller that reads the declaration over
  # HTTP can hand `runVatDeclarationChecks` the input for
  # VAT_ACCOUNT_WITHOUT_RUTA. Produced by `vatAccountsWithoutRuta()`
  # (lib/reports/vat-declaration.ts), never by hand.
  #
  # Optional because it crosses a JSON boundary: absent on a response from an
  # older deploy, and then the check stays silent rather than guessing.
  vatAccountsWithoutRuta: NotRequired[list[VatAccountWithoutRuta]]
  # The kontantmetoden year-end cut-off facts for this VAT period (#3440):
  # fiscal years of a cash company ending inside it whose cut-off is not
  # complete, and legacy cut-offs with vändning booked inside it. Feeds the
  # KONTANTMETOD_CUTOFF_INCOMPLETE and LEGACY_KONTANTMETOD_VANDNING warnings.
  # Produced by `fetchKontantmetodCutoffVatFacts()`
  # (lib/vat/kontantmetod-cutoff-vat-facts.ts), only by the routes that serve
  # the declaration for review; absent means "not checked", never "complete".
  kontantmetodCutoff: NotRequired[KontantmetodCutoffVatFacts]
  # Supporting data
  # Verifikat in the period from customer invoices (booking, payment, cash
  # payment, credit note), not invoices: a paid invoice counts twice.
  invoiceCount: int
  # Verifikat in the period booked from bank transactions.
  transactionCount: int
  # Breakdown by source
  breakdown: VatDeclarationBreakdown


# Labels for VAT rutor
VAT_RUTA_LABELS: dict[str, str] = {
  "ruta05": "Momspliktig försäljning",
  "ruta06": "Momspliktiga uttag",
  "ruta07": "Vinstmarginalbeskattning",
  "ruta08": "Hyresinkomster (frivillig beskattning)",
  "ruta10": "Utgående moms 25%",
  "ruta11": "Utgående moms 12%",
  "ruta12": "Utgående moms 6%",
  "ruta20": "Inköp av varor från annat EU-land",
  "ruta21": "Inköp av tjänster från annat EU-land",
  "ruta22": "Inköp av tjänster från land utanför EU",
  "ruta23": "Inköp av varor i Sverige",
  "ruta24": "Övriga inköp av tjänster i Sverige",
  "ruta30": "Utgående moms 25% (omvänd skattskyldighet)",
  "ruta31": "Utgående moms 12% (omvänd skattskyldighet)",
  "ruta32": "Utgående moms 6% (omvänd skattskyldighet)",
  "ruta35": "Varuförsäljning till annat EU-land",
  "ruta36": "Varuförsäljning utanför EU (export)",
  "ruta37": "Mellanmans inköp vid trepartshandel",
  "ruta38": "Mellanmans försäljning vid trepartshandel",
  "ruta39": "Försäljning av tjänster till EU-land",
  "ruta40": "Övrig försäljning av tjänster utomlands",
  "ruta41": "Försäljning med omvänd skattskyldighet (Sverige)",
  "ruta42": "Övrig momsfri försäljning m.m.",
  "ruta48": "Ingående moms att dra av",
  "ruta49": "Moms att betala/återfå",
  "ruta50": "Beskattningsunderlag vid import",
  "ruta60": "Utgående moms 25% import",
  "ruta61": "Utgående moms 12% import",
  "ruta62": "Utgående moms 6% import",
}


# ============================================================
# Event Payload Placeholder Types
# ============================================================
# Credit note is an invoice with a credited_invoice_id
class CreditNote(Invoice):
  credited_invoice_id: str


# ============================================================
# Document Archive Types
# ============================================================
type DocumentUploadSource = Literal[
  "camera",
  "file_upload",
  "email",
  "e_invoice",
  "scan",
  "api",
  "system",
  "whatsapp",
  # Fetched by the receipt hunt out of a connected mailbox.
  "mail_hunt",
]


class DocumentAttachment(TypedDict):
  id: str
  user_id: str
  company_id: str
  storage_path: str
  file_name: str
  file_size_bytes: int | None
  mime_type: str | None
  sha256_hash: str
  version: int
  original_id: str | None
  superseded_by_id: str | None
  is_current_version: bool
  uploaded_by: str | None
  upload_source: DocumentUploadSource | None
  digitization_date: str | None
  journal_entry_id: str | None
  journal_entry_line_id: str | None
  prev_version_hash: str | None
  last_integrity_check_at: str | None
  created_at: str
  updated_at: str


# ============================================================
# Audit Log Types
# ============================================================
type AuditAction = Literal[
  "INSERT",
  "UPDATE",
  "DELETE",
  "COMMIT",
  "REVERSE",
  "CORRECT",
  "LOCK_PERIOD",
  "CLOSE_PERIOD",
  "DOCUMENT_DELETE_BLOCKED",
  "RETENTION_BLOCK",
  "SECURITY_EVENT",
  "INTEGRITY_FAILURE",
  "COMMITTED_AT_OVERRIDE",
  "RESET_SNAPSHOT",
  # A guard that warns before a booking was deliberately overridden. Which
  # guard, what it would have flagged and the voucher it was overridden for
  # live in new_state (migration 20260914150102).
  "GUARD_BYPASSED",
]


class AuditLogEntry(TypedDict):
  id: str
  # Nullable in the database and genuinely null in practice: write_audit_log()
  # falls back to auth.uid(), which is NULL for a service-role or global write
  # (the company-less salary_payroll_config rows are the standing example).
  user_id: str | None
  company_id: str | None
  action: AuditAction
  table_name: str | None
  record_id: str | None
  actor_id: str | None
  actor_type: Literal["user", "api_key", "mcp_oauth", "cron", "agent_chat", "system", "service_account"] | None
  actor_label: str | None
  old_state: dict[str, Any] | None
  new_state: dict[str, Any] | None
  description: str | None
  created_at: str


# ============================================================
# Voucher Gap Detection
# ============================================================
class VoucherGap(TypedDict):
  gap_start: int
  gap_end: int
  series: str


class SequenceMismatch(TypedDict):
  series: str
  sequenceCounter: int
  actualMax: int


# ============================================================
# Year-End Closing Types (Årsbokslut)
# ============================================================
#
# Stable machine codes for year-end readiness blockers. One code per
# blockers.push site in validateYearEndReadiness: the wizard matches on
# these to attach remediation links, so codes must never be renamed once
# shipped. The Swedish message stays the display text.
type YearEndBlockerCode = Literal[
  "PERIOD_NOT_FOUND",
  "PERIOD_NOT_ENDED",
  "PERIOD_ALREADY_CLOSED",
  "PERIOD_LOCKED",
  "CLOSING_ENTRY_EXISTS",
  "DRAFT_ENTRIES",
  "DRAFT_CHECK_FAILED",
  "UNEXPLAINED_VOUCHER_GAP",
  "SEQUENCE_COUNTER_BEHIND",
  "TRIAL_BALANCE_UNBALANCED",
  "CONTINUITY_MISMATCH",
  "NEXT_PERIOD_HAS_IB",
  "NEXT_PERIOD_NOT_CALENDAR_YEAR",
  "NEXT_PERIOD_OVERLAPS",
  "KONTANTMETOD_CUTOFF_REQUIRED",
  "KONTANTMETOD_CUTOFF_CHECK_FAILED",
  "UNBOOKED_TRANSACTIONS",
  "UNBOOKED_CHECK_FAILED",
  "PRIOR_RESULT_NOT_DISPOSED",
  "PRIOR_RESULT_OVER_DISPOSED",
  "SIE_IMPORT_UNFINISHED",
  "VOUCHER_GAP_CHECK_FAILED",
  "COMPANY_LOCK_DATE",
  "COMPANY_LOCK_DATE_CHECK_FAILED",
]


class YearEndBlocker(TypedDict):
  code: YearEndBlockerCode
  # Swedish, user-facing: bokslut is a stays-Swedish surface.
  message: str


class YearEndValidation(TypedDict):
  ready: bool
  # Blocking errors with stable machine codes.
  blockers: list[YearEndBlocker]
  # Blocker messages only; mirrors `blockers`. Kept so existing consumers
  # of the string list (v1 compliance check, MCP tool) stay unchanged.
  errors: list[str]
  warnings: list[str]
  draftCount: int
  voucherGaps: list[VoucherGap]
  unexplainedGaps: list[VoucherGap]
  sequenceMismatches: list[SequenceMismatch]
  trialBalanceBalanced: bool
  # Bank transactions in the period with no verifikat (untriaged +
  # business-confirmed-but-unbooked). Blocking: lockPeriod refuses to lock
  # over them, so surfacing the count here stops executeYearEndClosing from
  # aborting mid-flow at the lock step. Optional: absent on the early
  # period-not-found return.
  unbookedTransactionCount: NotRequired[int]


class YearEndPreviewResultAccountSummary(TypedDict):
  account_number: str
  account_name: str
  amount: Decimal


class YearEndPreview(TypedDict):
  netResult: Decimal
  closingAccount: str
  closingAccountName: str
  closingLines: list[CreateJournalEntryLineInput]
  resultAccountSummary: list[YearEndPreviewResultAccountSummary]
  currencyRevaluation: "CurrencyRevaluationPreview | None"
  # True when an aktiebolag is about to close a profit year with no tax
  # account (89xx except 8999) among the accounts being closed. Advisory
  # only, never a blocker: zero tax is legitimate with underskottsavdrag.
  bolagsskattMissing: bool
  # The second verifikat the close books: the omföring of the result off the
  # result account in the next period. Null when the form closes straight
  # into equity (enskild firma), when there is no result to move, and inside
  # the close itself (which books it instead).
  resultAppropriation: "ResultAppropriationPreview | None"


# The year-open omföring av föregående års resultat that executeYearEndClosing
# books in the next period (step 11), estimated before the close by the same
# rule (planResultAppropriation). Snake_case like the other preview rows: MCP
# returns it verbatim.
class ResultAppropriationPreview(TypedDict):
  # The form's result account the result leaves (aktiebolag 2099, ideell förening 2069).
  from_account: str
  # Where it is carried (aktiebolag 2098, ideell förening 2068).
  to_account: str
  # Estimated, öre-rounded; 0 when skipped. What the result account will
  # carry into the next period (its balance now plus this year's result,
  # balansdagen FX revaluation included) less what a disposition already
  # booked there moved. Later bookings in the year change it.
  amount: Decimal
  # profit: debit from_account, credit to_account; loss: the reverse.
  direction: Literal["profit", "loss"]
  # The next period's first day.
  entry_date: str
  # Why no omföring will be booked, null when one will: already_disposed =
  # dispositions booked by hand in the next period moved all of it (PostHog
  # PH 108); already_booked = a live omföring is already there.
  skipped_reason: Literal["already_disposed", "already_booked"] | None
  # Verifikat in the next period that already moved part or all of it.
  disposed_by: list[str]


class YearEndResult(TypedDict):
  closingEntry: JournalEntry
  nextPeriod: FiscalPeriod
  openingBalanceEntry: JournalEntry
  revaluationEntry: JournalEntry | None
  # Year-open omföring av föregående års resultat (Dr 2099 / Cr 2098) posted
  # into the new period so 2099 "Årets resultat" starts the year at zero.
  # Aktiebolag only; null for enskild firma or when 2099 carried no balance.
  # The further disposition 2098 → 2091/2898 is the stämma's decision and is
  # intentionally left to a separate step.
  resultAppropriationEntry: JournalEntry | None
  # True when the year-open omföring (2099 → 2098) was attempted but threw.
  # The close + IB are already valid and immutable, so the failure is
  # non-fatal to the year-end itself, but it leaves 2099 carrying the prior
  # result into the new period, which is non-compliant. Surfaced so the UI can
  # alert the user (and an alertable log line fires server-side); the
  # retroactive catch-up script (scripts/repair-result-appropriation.ts) then
  # posts the missing omföring. False on success or when there was nothing to do.
  resultAppropriationFailed: bool
  # IB/UB reconciliation per balance sheet account, computed after the
  # opening balances are posted. Surfaced to the UI's ResultStep so the
  # user can verify continuity before navigating away. Always within
  # ORE_TOLERANCE, otherwise executeYearEndClosing would have thrown.
  continuity: NotRequired["ContinuityCheckResult"]


# ============================================================
# Asset Register Types (Anläggningsregister)
# ============================================================
type AssetCategory = Literal[
  "immaterial",
  "building",
  # Mark: never depreciated (unlimited useful life, K2 10.29, K3 17.4);
  # useful_life_months is 0.
  "land",
  "land_improvement",
  "machinery",
  "equipment",
  "vehicle",
  "computer",
  "other_tangible",
]


# Read type includes historical per-asset tax-method values retained on
# disposed rows. New and active assets may only be written as linear.
type DepreciationMethod = Literal["linear", "declining_balance_30", "declining_balance_20", "restvardesavskrivning_25"]


type WritableDepreciationMethod = Literal["linear"]


type AssetDisposalType = Literal["sale", "scrap", "business_transfer"]


# How the asset came onto the books: bought, taken over in a rörelseförvärv
# (inkråmsförvärv) or a fusion, or moved in from another balance sheet post
# (varulager, pågående nyanläggningar). The note on anläggningstillgångar
# (ÅRL 5 kap. 8 §) shows each on its own row.
type AssetAcquisitionType = Literal["purchase", "business_acquisition", "merger", "reclassification"]


type AssetJamkningDirection = Literal["increase", "decrease", "none", "transferred"]


# K3 component as callers write it (BFNAR 2012:1 17.4: komponentavskrivning):
# the create and update input of a component, and the read-only projection
# on `Asset.k3_components`. The register itself is `AssetComponent`
# (public.asset_components); the projection lists its active rows with
# their `component_id`.
#
# Validation (lib/bokslut/assets/k3-components.ts): costs sum to the asset's
# acquisition cost, cost > 0, a positive whole number of months or null for
# a component that is not depreciated (mark, K3 17.13), salvage value between
# 0 and the cost, an opening amount with its date.
class K3Component(TypedDict):
  # Set on an existing component (update input, projection).
  component_id: NotRequired[str]
  name: str
  cost: Decimal
  # null: not depreciated (mark has an unlimited useful life, K3 17.13).
  useful_life_months: int | None
  salvage_value: NotRequired[Decimal]
  # Defaults to the asset's acquisition date.
  acquisition_date: NotRequired[str | None]
  # K3 17.18: when the component can be used. Defaults to its acquisition date.
  depreciation_start_date: NotRequired[str | None]
  # Accumulated depreciation before the component's history in Accounted.
  opening_accumulated_depreciation: NotRequired[Decimal]
  opening_depreciation_date: NotRequired[str | None]


# One row of public.asset_components: a component of a fixed asset with its
# own plan and history (K3 17.4-17.5A, 17.13, 17.18, 17.21A). NUMERIC
# columns arrive as strings from PostgREST.
class AssetComponent(TypedDict):
  id: str
  user_id: str
  company_id: str
  asset_id: str
  name: str
  cost: Decimal | str
  useful_life_months: int | None
  salvage_value: Decimal | str
  acquisition_date: str
  depreciation_start_date: str | None
  opening_accumulated_depreciation: Decimal | str
  opening_depreciation_date: str | None
  replaces_component_id: str | None
  derecognised_at: str | None
  derecognition_journal_entry_id: str | None
  derecognition_depreciation: Decimal | str
  sort_order: int
  created_at: str
  updated_at: str


class AssetValueAdjustmentJournalEntry(TypedDict):
  status: JournalEntryStatus


# One row of public.asset_value_adjustments: a posted nedskrivning or its
# reversal (ÅRL 4:5, K3 27), per component for a component asset. It counts
# while its voucher is posted; `journal_entry.status` is embedded by the
# asset reads so a storno ('reversed') takes it out. NUMERIC columns arrive
# as strings from PostgREST.
class AssetValueAdjustment(TypedDict):
  id: str
  asset_id: str
  component_id: str | None
  kind: Literal["impairment", "impairment_reversal"]
  # The balansdag the recoverable amount was assessed on.
  adjustment_date: str
  fiscal_period_id: str
  amount: Decimal | str
  recoverable_amount: Decimal | str | None
  reason: str
  expense_account: str
  accumulated_account: str
  journal_entry_id: str
  journal_entry: NotRequired[AssetValueAdjustmentJournalEntry | None]
  created_at: str


class Asset(TypedDict):
  id: str
  user_id: str
  company_id: str
  name: str
  category: AssetCategory
  acquisition_date: str
  acquisition_cost: Decimal
  salvage_value: Decimal
  # 0 for land (category 'land'): not depreciated.
  useful_life_months: int
  # K3 17.18: the day depreciation starts (the asset can be used). Null:
  # the acquisition date. Optional so rows read before the column existed
  # stay valid.
  depreciation_start_date: NotRequired[str | None]
  # IL 19 kap. 5 § / 20 kap. 5 §: tax depreciation in percent a year of a
  # building or markanläggning; null when no tax plan is stated.
  tax_depreciation_rate: NotRequired[Decimal | str | None]
  # The day the tax plan starts; null: the acquisition date.
  tax_depreciation_from: NotRequired[str | None]
  # IL 19 kap. 5 a §: primäravdrag on a newly built hyreshus.
  tax_primary_allowance: NotRequired[bool]
  # Set by the database when the tax plan is stated: the plan applies to
  # fiscal years starting on or after it, never to a year already closed
  # or locked, so a declared INK2 never moves.
  tax_plan_applies_from: NotRequired[str | None]
  # The company's own development capitalised under the K3
  # aktiveringsmodell (18.7), on 101x: what the fond för
  # utvecklingsutgifter follows (ÅRL 4 kap. 2 §). False for a purchased
  # intangible, wherever it sits.
  own_development: NotRequired[bool]
  depreciation_method: DepreciationMethod
  bas_asset_account: str
  bas_accumulated_account: str
  bas_expense_account: str
  # Deprecated legacy field. New tax depreciation is pooled per fiscal
  # period and ordinary per-asset depreciation is linear.
  restvarde_target: Decimal | None
  # How the asset came onto the books. Absent on rows read before the
  # column existed: a purchase.
  acquisition_type: NotRequired[AssetAcquisitionType]
  disposed_at: str | None
  disposed_proceeds: Decimal | None
  # How the asset left the register. Null for legacy disposal records.
  disposal_type: NotRequired[AssetDisposalType | None]
  # Posted voucher that atomically completed the disposal.
  disposal_journal_entry_id: NotRequired[str | None]
  # Output VAT on disposal proceeds (ML 3 kap 3 § / 7 kap 3 §). Defaults to
  # 0: only nonzero when the sale was momspliktig. The VAT account
  # (2611/2621/2631) is derived from disposed_vat_treatment.
  disposed_proceeds_vat: Decimal
  # VAT treatment applied to disposal proceeds. Null for legacy disposals
  # without VAT data. Constrained by DB CHECK to the same enum as
  # VatTreatment.
  disposed_vat_treatment: VatTreatment | None
  # Absolute input VAT adjustment under ML (2023:200), chapter 15.
  jamkning_amount: Decimal
  # Remaining months in the korrigeringstid at disposal date. Audit
  # metadata only: the booking sits on the journal entry.
  jamkning_remaining_months: int | None
  # Total korrigeringstid in months: 60 (lös egendom) or 120 (fastighet /
  # markanläggning). Audit metadata.
  jamkning_total_months: int | None
  # Original input VAT that was deducted at acquisition. Audit metadata
  # the user supplies (or the system derives from the supplier invoice).
  jamkning_original_input_vat: Decimal | None
  # Current-law adjustment metadata. Old month fields remain for legacy rows.
  jamkning_direction: NotRequired[AssetJamkningDirection | None]
  jamkning_remaining_years: NotRequired[int | None]
  jamkning_total_years: NotRequired[int | None]
  jamkning_original_deduction_percent: NotRequired[Decimal | None]
  jamkning_new_deduction_percent: NotRequired[Decimal | None]
  # Read-only projection of the active components (component_id, name,
  # cost, life, salvage), kept by a database trigger. Null for an asset
  # without components. Write components through the register
  # (asset_components), never this column.
  k3_components: list[K3Component] | None
  # The component register rows, embedded by listAssets/getAsset
  # (components:asset_components(*)), derecognised ones included. Absent
  # when a caller selected only the asset row.
  components: NotRequired[list[AssetComponent]]
  # Posted nedskrivningar and reversals, embedded by listAssets/getAsset
  # (value_adjustments:asset_value_adjustments(...)). Absent when a caller
  # selected only the asset row.
  value_adjustments: NotRequired[list[AssetValueAdjustment]]
  # Ackumulerad avskrivning booked before the asset entered Accounted (a
  # previous system), stated per `opening_depreciation_date`. Never posted
  # by Accounted: the amount is already in the imported 12x9 balance. The
  # engine counts it as depreciation on the books through that date and
  # plans the rest from there. 0 with a null date for assets bought while
  # on Accounted. NUMERIC arrives as a string from PostgREST. Optional on
  # the type so rows read before the column existed stay valid.
  opening_accumulated_depreciation: NotRequired[Decimal | str | None]
  opening_depreciation_date: NotRequired[str | None]
  # Building: the property designation and the latest taxeringsvärde
  # (Bolaget, lib/bokslut/assets/identification.ts). Optional on the type
  # so rows read before the columns existed stay valid.
  fastighetsbeteckning: NotRequired[str | None]
  taxeringsvarde: NotRequired[Decimal | str | None]
  # Vehicle: the registration number and the bilförmån it is used for.
  registration_number: NotRequired[str | None]
  employee_benefit_id: NotRequired[str | None]
  notes: str | None
  created_at: str
  updated_at: str


# ============================================================
# IB/UB Continuity Check Types (Avstämning ingående/utgående balans)
# ============================================================
class ContinuityDiscrepancy(TypedDict):
  account_number: str
  account_name: str
  previous_ub_net: Decimal
  current_ib_net: Decimal
  difference: Decimal


class ContinuityCheckResult(TypedDict):
  valid: bool
  period_name: str
  previous_period_name: str | None
  discrepancies: list[ContinuityDiscrepancy]
  checked_accounts: int


# ============================================================
# Currency Revaluation Types (Omvärdering utländsk valuta)
# ============================================================
class RevaluationItem(TypedDict):
  type: Literal["receivable", "payable"]
  source_id: str
  reference: str
  currency: Currency
  amount_in_currency: Decimal
  original_rate: Decimal
  closing_rate: Decimal
  original_sek: Decimal
  closing_sek: Decimal
  difference_sek: Decimal


class CurrencyRevaluationPreview(TypedDict):
  items: list[RevaluationItem]
  lines: list[CreateJournalEntryLineInput]
  closingRates: dict[str, Decimal]
  totalGain: Decimal
  totalLoss: Decimal
  netEffect: Decimal


class CurrencyRevaluationResult(TypedDict):
  entry: JournalEntry
  preview: CurrencyRevaluationPreview


# ============================================================
# Invoice Reminder Types (Betalningspåminnelser)
# ============================================================
# Response type from customer action
type ReminderResponseType = Literal["marked_paid", "disputed"]


# Invoice reminder record
class InvoiceReminder(TypedDict):
  id: str
  invoice_id: str
  user_id: str
  company_id: str
  reminder_level: Literal[1, 2, 3]
  # Null until the provider accepted the reminder.
  sent_at: str | None
  email_to: str
  response_type: ReminderResponseType | None
  response_at: str | None
  # The customer's note with the answer (answer page), at most 1000 characters.
  response_note: str | None
  action_token: str
  action_token_used: bool
  created_at: str
  # Dröjsmålsränta + lagstadgad påminnelseavgift (Räntelagen §6, Lag 1981:739)
  interest_amount: Decimal
  interest_rate: Decimal | None
  interest_from_date: str | None
  interest_days: int | None
  reminder_fee: Decimal
  fee_journal_entry_id: str | None
  # The sender's ledger (migration 20261026233000): reserved before the send,
  # then sent or failed; the provider's id finds it again on a bounce.
  status: Literal["reserved", "sent", "failed"]
  channel: Literal["email"]
  # approved, automatic or manual; null on the old sender's rows.
  mode: Literal["approved", "automatic", "manual"] | None
  subject: str | None
  provider: str | None
  provider_message_id: str | None
  provider_status: InvoiceDeliveryProviderStatus | None
  provider_status_at: str | None
  provider_status_detail: str | None
  error_code: str | None
  failed_at: str | None


# ============================================================
# Transaction Ingestion Types (re-exported for extension use)
# ============================================================
# Normalized transaction input for the generic ingestion pipeline
class RawTransaction(TypedDict):
  date: str
  description: str
  amount: Decimal
  currency: str
  external_id: str
  mcc_code: NotRequired[int | None]
  merchant_name: NotRequired[str | None]
  reference: NotRequired[str | None]
  bank_connection_id: NotRequired[str | None]
  import_source: NotRequired[str]
  # Counterparty IBAN from PSD2 (creditor for outflows, debtor for inflows).
  # Used by the own-account transfer detector: when this matches another
  # cash_accounts row for the same company, both legs auto-book as a transfer.
  counterparty_iban: NotRequired[str | None]
  # Bankgiro / Plusgiro / BBAN fallback when no IBAN is available (typical
  # for Swedish domestic transfers). Kept distinct from IBAN so matching
  # doesn't accidentally collide BG numbers with IBAN strings.
  counterparty_account: NotRequired[str | None]
  # Payment rail the source already knows structurally (e.g. the Stripe feed's
  # balance-transaction type). Beats every ingest-side heuristic; leave unset
  # to let classifyTransactionMethod() derive it from codes/description/MCC.
  transaction_method: NotRequired[TransactionMethod | None]
  # ISO 20022 bank transaction code from PSD2, verbatim (e.g. PMNT-CCRD-POSD).
  bank_transaction_code: NotRequired[str | None]
  # ASPSP-proprietary transaction code from PSD2, verbatim.
  proprietary_bank_transaction_code: NotRequired[str | None]
  # Value date as the bank reports it; `date` stays the booking date.
  value_date: NotRequired[str | None]
  # End-to-end id the paying side sent (settles a bank payment order).
  end_to_end_id: NotRequired[str | None]
  # The bank's or aggregator's own id for the row. Traceability only, never a dedupe key.
  provider_transaction_id: NotRequired[str | None]
  # The archived raw bank response (document_attachments) this row arrived in.
  raw_document_id: NotRequired[str | None]
  # The counterparty's organisationsnummer, digits only, when the bank's enrichment names it.
  counterparty_org_number: NotRequired[str | None]
  # The buyer's countries on a sale, as the source states them (the Stripe
  # feed's charge): the billing address's and the card's, ISO 3166-1
  # alpha-2. Kept apart, never one folded into the other: they can differ.
  billing_country: NotRequired[str | None]
  card_country: NotRequired[str | None]
  # A row of a sale Stripe made as the seller to the end customer (Stripe
  # Managed Payments), as the sale's PaymentIntent states it. Only the
  # Stripe feed sets it.
  stripe_managed_payments: NotRequired[bool]
  # The amount in the currency the payment was made in, when that differs from the account currency.
  instructed_amount: NotRequired[Decimal | None]
  # The currency of instructed_amount.
  instructed_currency: NotRequired[str | None]
  # The bank's rate from instructed_currency into the account currency. Stored
  # on a SEK account only (the row's own amount is already SEK); a
  # foreign-currency account keeps the Riksbanken SEK rate ingest fetches,
  # which is what transactions.exchange_rate means there.
  exchange_rate: NotRequired[Decimal | None]
  # The account balance after this row, when the bank reports it (never for a personal account).
  balance_after: NotRequired[Decimal | None]
  # The bank's isEnriched flag: the row has been through its daily enrichment. Null when the bank sends none.
  is_enriched: NotRequired[bool | None]
  # The Bankgirot split behind this row (Open Payments only): one part per
  # payer of a deposit or payee of a payout, in the bank's order. Stored in
  # bank_transaction_parts beside the row; never changes the row's own
  # amount, date or text. Null or absent when the bank sent no split.
  parts: NotRequired["list[BankTransactionPartInput] | None"]


# One part of a Bankgirot split as the bank feed delivers it (the shape of
# @accounted/connect-contract's bankTransactionPartSchema).
class BankTransactionPartInput(TypedDict):
  # Signed like the parent: a deposit's parts are positive.
  amount: Decimal
  currency: str
  # debtorName on a deposit, creditorName on a payout.
  counterparty_name: str | None
  # Digits only (10-digit organisationsnummer; a 12-digit form drops the 16 prefix).
  counterparty_org_number: str | None
  # Bankgiro, plusgiro, BBAN or IBAN, as the bank gives it.
  counterparty_account: str | None
  # The structured reference (OCR first), when the part carries one.
  reference: str | None
  # referredDocumentInformation[].number, deduped; [] when none.
  invoice_numbers: list[str]
  # The unstructured remittance information, joined.
  message: str | None
  # The alias row's transactionId or entryReference at the bank.
  provider_part_id: str | None


# Why ingest suggested an invoice for a part (bank_transaction_parts.suggestion_reason).
type BankTransactionPartSuggestionReason = Literal["ocr_exact", "invoice_number", "amount_only"]


# A stored part of a Bankgirot split (bank_transaction_parts).
class BankTransactionPart(BankTransactionPartInput):
  id: str
  company_id: str
  transaction_id: str
  # The bank's order, from 1.
  seq: int
  suggested_invoice_id: str | None
  suggested_supplier_invoice_id: str | None
  suggestion_reason: BankTransactionPartSuggestionReason | None
  created_at: str
  updated_at: str


# Internal bank-fetch context. Its token is revalidated within each database write.
class BankIngestRoute(TypedDict):
  connectionId: str
  sessionId: str
  accountUid: str
  cashAccountId: str
  ledgerAccount: str
  currency: str
  token: str
  # The service that reaches the bank (bank_connections.aggregator); absent from routes resolved before 20261012120000.
  aggregator: NotRequired[Literal["enable_banking", "open_payments"]]
  # The bank an Open Payments consent is bound to; null for Enable Banking.
  bic: NotRequired[str | None]


# Options for the transaction ingestion pipeline
class IngestOptions(TypedDict):
  # Required by the PSD2 extension; manual and file imports do not provide this.
  bankRoute: NotRequired[BankIngestRoute]
  # Skip auto-categorization (mapping engine + journal entry creation).
  # Reconciliation and invoice matching still run.
  # Used when SIE-imported entries overlap the sync date range
  # to prevent double-booking.
  skipAutoCategorization: NotRequired[bool]
  # Override the default settlement account (1930) for bank transactions.
  # Used when importing to a secondary bank account (e.g., 1931).
  settlementAccount: NotRequired[str]
  # Only INSERT transactions + dedup. Skip reconciliation, invoice matching,
  # supplier matching, and auto-categorization. For viewer imports.
  rawInsertOnly: NotRequired[bool]
  # The bank_file_imports batch id to stamp on every inserted row
  # (transactions.bank_file_import_id). Set by the bank-file import paths
  # so "undo this import" can scope its bulk delete to exactly this batch.
  # Omitted by every other caller (PSD2 sync, MCP): those rows stay NULL.
  bankFileImportId: NotRequired[str]
  # The feed states that every external_id in this batch is the source's own
  # per-booking reference: the same booking always arrives under the same id
  # (across re-fetches and sessions), and a different id is a different
  # booking.
  #
  # With that statement the content bridge never lets a stored row of the
  # SAME feed (same import_source, same bank connection) absorb an incoming
  # row that carries another id: two identical fees on one day with two bank
  # references are two movements. Everything the ids cannot speak to still
  # dedups on content and count: a bank file followed by the feed, a switch
  # to another provider, a booked hand-entered row, a stored row without an
  # id.
  #
  # Never set it for ids derived from content or position (CSV row hashes,
  # the buildStableExternalIds occurrence index): those can change for the
  # same booking, and the bridge is what catches that. The rows must carry an
  # import-feed import_source: it is the id namespace, so a new provider or a
  # new id scheme takes a new label.
  stableExternalIds: NotRequired[bool]
  # The feed's reading of a bank text it lists as booked but does not take
  # as booked: a Nordea card hold (crm#2076, isNordeaCardHold). The feed
  # leaves such rows out of the batch. One stored before it did, by this feed
  # or the other one, ignored or not, still holds its occurrence index.
  # Re-keying never gives it an incoming row (reconcileStableExternalIds) and
  # it is no cross-channel mirror twin (decideIngestRow), so a purchase booked
  # on its day for its amount takes a fresh id instead of being skipped as its
  # duplicate. Read from the stored row's original_description.
  isNotBooked: NotRequired[Callable[[str], bool]]


# Why the ingest pipeline did not insert a row.
# - `external_id_match`: the row's external_id is already stored (exact key).
# - `content_match_booked`: a stored BOOKED row stands for the same movement
#   by content (same date, amount, currency and account, and a bridging
#   description or a count-symmetric mirror).
# - `content_match_unbooked`: the same, against a stored UNBOOKED row from an
#   import feed.
type IngestSkipReason = Literal["external_id_match", "content_match_booked", "content_match_unbooked"]


# One incoming row the pipeline skipped as already stored, and what it matched.
class IngestSkippedRow(TypedDict):
  # The external_id the caller sent for the row.
  external_id: str
  reason: IngestSkipReason
  # external_id of the stored row that stands for it; null when that row has none.
  matched_external_id: str | None
  # id of the stored row; null when it is not known (an id stored by a concurrent writer).
  matched_transaction_id: str | None


class IngestResultFirstError(TypedDict):
  message: str
  code: NotRequired[str | None]
  details: NotRequired[str | None]
  hint: NotRequired[str | None]


# Result of the transaction ingestion pipeline
class IngestResult(TypedDict):
  imported: int
  # Rows skipped as already stored: the length of `skipped`, the sum of `duplicates_by_reason`.
  duplicates: int
  # `duplicates` split by reason, so a content match (a judgement call) is
  # never mistaken for an exact external_id match.
  duplicates_by_reason: NotRequired[dict[IngestSkipReason, int]]
  # Every skipped row, in input order, with the stored row it matched.
  skipped: NotRequired[list[IngestSkippedRow]]
  reconciled: int
  auto_categorized: int
  auto_matched_invoices: int
  errors: int
  transaction_ids: list[str]
  # Stored rows an Open Payments re-read updated with richer data (a
  # reference, a payer, an organisationsnummer, the enriched flag) instead of
  # only skipping them as duplicates. Optional: only that feed produces it.
  enriched_updated: NotRequired[int]
  # Income rows booked against their customer invoice on arrival, without a
  # person (company_settings.auto_book_customer_payments; a deposit's split
  # counts once). Counted in auto_matched_invoices too. Omitted when none.
  auto_booked_payments: NotRequired[int]
  # Bank-feed rows set aside because their currency is not the bank account's
  # (IngestOptions.bankRoute), counted per currency code. Not imported, not
  # duplicates and not errors: the rest of the batch goes in. Omitted when
  # every row matched.
  other_currency: NotRequired[dict[str, int]]
  # First insert error encountered, surfaced for debugging. Optional.
  first_error: NotRequired[IngestResultFirstError]


# ── Webshop orders (Orders page; synced by the woocommerce/shopify/zettle extensions, read from a Kustom settlement file) ──
type WebshopPlatform = Literal["woocommerce", "shopify", "zettle", "kustom"]


type WebshopOrderRowType = Literal["order", "refund"]


# One VAT rate bucket of an order, in the order's currency.
class WebshopVatBreakdownLine(TypedDict):
  # Percent as a number (25, 12, 6, 0).
  rate: Decimal
  net: Decimal
  tax: Decimal


# One order line, in the order's currency.
class WebshopOrderLineItem(TypedDict):
  name: str
  quantity: Decimal
  total: Decimal
  total_tax: Decimal
  # Percent; null when the rate could not be resolved from tax_lines.
  vat_rate: Decimal | None


# Row shape of public.webshop_orders.
class WebshopOrder(TypedDict):
  id: str
  company_id: str
  user_id: str
  platform: WebshopPlatform
  # Normalized store host(+path); the identity frozen into external_id.
  store_scope: str
  store_label: str | None
  # Soft pointer to the platform's *_connections row (no FK).
  connection_id: str | None
  row_type: WebshopOrderRowType
  parent_order_id: str | None
  # Frozen feed scheme: woo_{scope}_order_{id} / woo_{scope}_refund_{id}.
  external_id: str
  platform_order_id: str
  order_number: str
  # Raw platform status (pending/processing/completed/refunded/...);
  # 'cancelled' when the store cancelled the order (WooCommerce's own status,
  # Shopify's cancelledAt).
  status: str
  is_paid: bool
  order_date: str
  paid_date: str | None
  currency: str
  # Gross incl. tax and shipping; negative on refund rows.
  total: Decimal
  total_tax: Decimal
  # Null until the FX rate resolves; booking is blocked while null.
  total_sek: Decimal | None
  exchange_rate: Decimal | None
  vat_breakdown: list[WebshopVatBreakdownLine]
  line_items: list[WebshopOrderLineItem]
  customer_name: str | None
  customer_company: str | None
  customer_email: str | None
  # Best effort; must be user-confirmed before use in legal fields.
  customer_orgnr: str | None
  # Order country, ISO 3166-1 alpha-2; drives the export/EU 0%-sale hint and
  # the bulk-book rate-0 guard. Per platform: WooCommerce stores the BILLING
  # country, Shopify the SHIPPING (destination) country, or the billing
  # country for an order with nothing to ship (digital products, services),
  # null for a local pickup or when the store withholds addresses.
  customer_country: str | None
  # The billing address the store sent with the order, on WooCommerce order
  # rows (null on the other platforms' rows and on refund rows). A customer
  # that the create-invoice route creates from the order gets it.
  customer_address_line1: str | None
  customer_address_line2: str | None
  customer_postal_code: str | None
  customer_city: str | None
  # Shopify: true when the store reported that no line of the order needs
  # shipping (digital products, services), on the order row and its refund
  # rows. The country rules then book a sale abroad as services
  # (country-routing.ts). False when a line ships, when that is not known,
  # and for every other platform.
  ships_nothing: bool
  payment_method: str | None
  payment_method_title: str | None
  gateway_reference: str | None
  # Order rows: informational sum of refunds seen so far.
  refunded_total: Decimal
  journal_entry_id: str | None
  invoice_id: str | None
  # Same money event already imported by the legacy transactions feed.
  legacy_transaction_id: str | None
  # Financial delta arrived from the store after booking froze this row.
  remote_changed_after_freeze: bool
  # User marked the row as booked/handled outside the integration.
  manually_booked_at: str | None
  manually_booked_by: str | None
  # Optional informational reference to the existing verifikat.
  manually_booked_journal_entry_id: str | None
  # The manual mark voids the row (makulerad): the store cancelled the order
  # and nothing is booked. False when the mark says it was booked outside.
  manually_voided: bool
  created_at: str
  updated_at: str


class WebshopPaymentMethodPolicyBook(TypedDict):
  mode: Literal["book"]
  account: str


class WebshopPaymentMethodPolicyInvoice(TypedDict):
  mode: Literal["invoice"]


# Per-payment-method booking policy in webshop_store_settings.
type WebshopPaymentMethodPolicy = WebshopPaymentMethodPolicyBook | WebshopPaymentMethodPolicyInvoice


class WebshopCountryAccountRuleAccounts(TypedDict):
  country: str
  vat_rate: Decimal | None
  mode: Literal["accounts"]
  revenue_account: str
  vat_account: str | None


class WebshopCountryAccountRuleSwedish(TypedDict):
  country: str
  vat_rate: Decimal | None
  mode: Literal["swedish"]
  revenue_account: NotRequired[str | None]


# Where an order shipped outside Sweden books, per destination country in
# webshop_store_settings.country_account_rules (lib/webshop-orders/
# country-routing.ts). `country` is an ISO 3166-1 alpha-2 code, or 'EU' /
# 'NON_EU' for every other country in or outside the EU. `vat_rate` is a
# percentage; null covers every rate that carries VAT (a 0 % bucket needs its
# own rule). 'accounts' books the bucket's net and VAT on the given accounts;
# 'swedish' books it like a Swedish sale (EU sales taxed in Sweden, below the
# distance-selling threshold): output VAT on the Swedish account for the
# rate, and the net on `revenue_account` when set (a ruta 05 account with the
# rule's rate), else on the default Swedish sales account for the rate.
type WebshopCountryAccountRule = WebshopCountryAccountRuleAccounts | WebshopCountryAccountRuleSwedish


# Row shape of public.webshop_store_settings.
class WebshopStoreSettings(TypedDict):
  id: str
  company_id: str
  user_id: str
  platform: WebshopPlatform
  store_scope: str
  payment_method_account_map: dict[str, WebshopPaymentMethodPolicy]
  country_account_rules: list[WebshopCountryAccountRule]
  created_at: str
  updated_at: str


# ── Invoice extraction (used by invoice-inbox extension and core utils) ──
type ExtractedDocumentKind = Literal["receipt", "supplier_invoice", "credit_note", "government_letter", "other"]


type ExtractedPaymentMethod = Literal["card", "swish", "cash", "invoice", "other"]


type ExtractedMerchantCategory = Literal["restaurant", "cafe", "taxi", "parking", "fuel", "grocery", "hotel", "other"]


type ExtractedLegibility = Literal["good", "partial", "unreadable"]


class InvoiceExtractionResultPayment(TypedDict):
  method: ExtractedPaymentMethod | None
  cardLast4: str | None


class InvoiceExtractionResultSupplier(TypedDict):
  name: str | None
  orgNumber: str | None
  vatNumber: str | None
  address: str | None
  bankgiro: str | None
  plusgiro: str | None
  # Payment details for a foreign supplier; read since 2026-09 so a betalfil can carry it.
  iban: NotRequired[str | None]
  bic: NotRequired[str | None]


class InvoiceExtractionResultInvoice(TypedDict):
  invoiceNumber: str | None
  invoiceDate: str | None
  dueDate: str | None
  paymentReference: str | None
  currency: str
  # Service/coverage window the invoice charges for: drives the
  # periodisering prefill. Optional: extractions from before the field
  # existed lack it.
  servicePeriodStart: NotRequired[str | None]
  servicePeriodEnd: NotRequired[str | None]
  # On a credit note: the number of the invoice it credits (ML 17 kap
  # 22 § requires the reference). Optional: older readings lack it.
  creditedInvoiceNumber: NotRequired[str | None]


class InvoiceExtractionResultTotals(TypedDict):
  subtotal: Decimal | None
  vatAmount: Decimal | None
  total: Decimal | None
  # Öresavrundning line on Swedish receipts; negative when rounded down.
  roundingAmount: NotRequired[Decimal | None]
  # BT-113: what the document deducts from the total as settled before
  # this payment (an applied account balance, a credit, a deposit, a gift
  # card), so the amount due is total minus it. Never a card or bank
  # payment of the document itself. Optional: older readings lack it.
  prepaidAmount: NotRequired[Decimal | None]
  # On a document with a row per party (a capital call, a cost split
  # between companies): the sum for all parties. total is then this
  # company's own row, never this figure. Information only: never booked,
  # never matched. Optional: older readings lack it.
  documentTotal: NotRequired[Decimal | None]


class InvoiceExtractionResultPages(TypedDict):
  total: int
  analyzed: int


class InvoiceExtractionResult(TypedDict):
  # Classification fields (2026-08): optional because extractions stored
  # before they existed lack them. They route UI emphasis and clarifying
  # questions only: never bookings.
  documentKind: NotRequired[ExtractedDocumentKind | None]
  merchantCategory: NotRequired[ExtractedMerchantCategory | None]
  legibility: NotRequired[ExtractedLegibility | None]
  purchaseTime: NotRequired[str | None]
  payment: NotRequired[InvoiceExtractionResultPayment | None]
  supplier: InvoiceExtractionResultSupplier
  invoice: InvoiceExtractionResultInvoice
  lineItems: list["ExtractedInvoiceLineItem"]
  totals: InvoiceExtractionResultTotals
  vatBreakdown: list["VatBreakdownItem"]
  # Amounts visible on non-invoice documents (bankintyg, avtal, contracts)
  # with no invoice-style total. Matching hint only, never booked. Optional:
  # extractions from before the field existed lack it.
  prominentAmounts: NotRequired[list["ProminentAmount"]]
  # 'prominent' = totals.total was promoted from the document's single
  # prominent amount (promoteSingleProminentAmount), not read off an invoice.
  # Matching treats such a total as fallback-grade; cleared when a user edits
  # totals.total.
  totalSource: NotRequired[Literal["prominent"] | None]
  # Set by the reader (never the model) when the seller it read off an
  # invoice or a credit note is the receiving company itself: the company's
  # own sales invoice, mailed or uploaded to the inbox (crm#1830). The
  # supplier block is emptied and documentKind is 'other' on such a reading,
  # so nothing treats it as a purchase. Read through isOwnIssuedInvoice
  # (lib/documents/inbox-kind.ts), which stops counting it once a person
  # names a seller or types the document.
  sellerIsOwnCompany: NotRequired[bool]
  confidence: Decimal
  suggestedTemplateId: NotRequired[str]
  # Set by the caller (not the model) when a long PDF was sliced before
  # extraction: fields were read from `analyzed` of `total` pages (the first
  # pages plus the last, where totals usually sit).
  pages: NotRequired[InvoiceExtractionResultPages]


class ExtractedInvoiceLineItem(TypedDict):
  description: str
  quantity: Decimal
  unitPrice: Decimal | None
  lineTotal: Decimal
  vatRate: Decimal | None
  accountSuggestion: str | None
  suggestedTemplateId: NotRequired[str]


class VatBreakdownItem(TypedDict):
  rate: Decimal
  base: Decimal
  amount: Decimal


# One amount printed on a non-invoice document, with the document's own label.
class ProminentAmount(TypedDict):
  amount: Decimal
  label: str | None


class KPIReportMonth(TypedDict):
  label: str
  income: Decimal
  expenses: Decimal
  net: Decimal


class KPIReportPeriod(TypedDict):
  start: str
  end: str


class KPIReportExpenseComposition(TypedDict):
  class4: Decimal
  class5: Decimal
  class6: Decimal
  class7: Decimal


class KPIReportTopExpenseAccount(TypedDict):
  account_number: str
  account_name: str
  total: Decimal


class KPIReportTopSupplier(TypedDict):
  supplier_id: str
  supplier_name: str
  total: Decimal


# KPI Report
class KPIReport(TypedDict):
  netResult: Decimal  # SEK
  cashPosition: Decimal  # SEK (sum of 19xx account balances)
  outstandingReceivables: Decimal  # SEK
  overdueReceivables: Decimal  # SEK
  vatLiability: Decimal  # SEK, moms on 26xx not yet moved by a momsredovisning (positive = owe, negative = refund); not ruta 49
  totalRevenue: Decimal  # SEK
  totalExpenses: Decimal  # SEK
  grossMargin: Decimal | None  # percentage, null if no revenue
  expenseRatio: Decimal | None  # percentage, null if no revenue
  avgPaymentDays: Decimal | None  # days, null if fewer than 5 paid invoices
  periodComplete: bool  # whether selected period is closed/complete
  months: list[KPIReportMonth]
  period: KPIReportPeriod
  expenseComposition: KPIReportExpenseComposition
  # Top expense accounts (BAS classes 4-7) for the period, largest first.
  topExpenseAccounts: list[KPIReportTopExpenseAccount]
  topSuppliers: list[KPIReportTopSupplier]
  # Foreign-currency supplier invoices excluded from `topSuppliers` because
  # they had neither a SEK total nor an exchange rate. Same contract as
  # `unconverted_fx_count` on the supplier ledger: excluded rows are counted,
  # not silently dropped.
  topSuppliersUnconvertedFxCount: int


class KPIPreferences(TypedDict):
  visibleKpis: list[str]
  kpiOrder: list[str]
  accountOverrides: dict[str, list[str]]
  # The month-by-month table (income, expenses, net) under the panes. A
  # boolean rather than a KPI_DEFINITIONS id on purpose: every stored row
  # already carries a complete kpiOrder, which would hide a new id (#2196).
  showMonthlyTable: bool


# ============================================================
# Salary Module Types (Lönehantering)
# ============================================================
type EmploymentType = Literal["employee", "company_owner", "board_member"]


type PersonnelCategory = Literal["arbetare", "tjansteman"]


type SalaryType = Literal["monthly", "hourly"]


type FSkattStatus = Literal["a_skatt", "f_skatt", "fa_skatt", "not_verified"]


type VacationRule = Literal["procentregeln", "sammaloneregeln", "none", "semesterersattning"]


type SalaryRunStatus = Literal["draft", "review", "approved", "paid", "booked", "corrected"]


type SalaryLineItemType = Literal[
  "monthly_salary",
  "hourly_salary",
  "overtime",
  "overtime_50",
  "overtime_100",
  "ob_weekday_evening",
  "ob_weekend",
  "ob_night",
  "ob_holiday",
  "bonus",
  "commission",
  "gross_deduction_pension",
  "gross_deduction_other",
  "benefit_car",
  "benefit_housing",
  "benefit_meals",
  "benefit_wellness",
  "benefit_bike",
  "benefit_other",
  "sick_karens",
  "sick_day2_14",
  "sick_day15_plus",
  "vab",
  "parental_leave",
  "unpaid_leave",
  "vacation",
  "semesterersattning",
  "traktamente_taxfree",
  "traktamente_taxable",
  "mileage_taxfree",
  "mileage_taxable",
  "expense_reimbursement",
  "net_deduction_advance",
  "net_deduction_union",
  "net_deduction_benefit_payment",
  "net_deduction_other",
  "oresavrundning",
  "correction",
  "other",
  # A row of words only, no money (lib/salary/text-rows.ts).
  "text",
]


type ShiftPremiumItemType = Literal["overtime_50", "overtime_100", "ob_weekday_evening", "ob_weekend", "ob_night", "ob_holiday"]


# How a premium hour is priced (migration 20261027213119):
#   percent_of_hourly  premium_percent of the hourly wage (hourly_divisor,
#                      when set, derives a monthly-paid employee's timlön
#                      as full-time månadslön / hourly_divisor);
#   monthly_divisor    månadslön / monthly_divisor, monthly-paid only;
#   sek_per_hour       fixed kronor per hour.
type ShiftPremiumAmountForm = Literal["percent_of_hourly", "monthly_divisor", "sek_per_hour"]


class ShiftPremiumRule(TypedDict):
  id: str
  company_id: str
  name: str
  applies_to_all_employees: bool
  applies_to_employee_ids: list[str]
  # ISO weekday array: 1 = Monday … 7 = Sunday.
  day_of_week: list[int]
  # 'HH:MM' or 'HH:MM:SS' (PostgreSQL TIME).
  start_time: str
  # 'HH:MM' or 'HH:MM:SS'. End values <= start mean the window wraps midnight.
  end_time: str
  amount_form: ShiftPremiumAmountForm
  # percent_of_hourly only (else null).
  premium_percent: Decimal | None
  # monthly_divisor only (else null).
  monthly_divisor: Decimal | None
  # sek_per_hour only (else null).
  sek_per_hour: Decimal | None
  # percent_of_hourly only, optional.
  hourly_divisor: Decimal | None
  # First date (inclusive). Null only on rules from before validity existed.
  valid_from: str | None
  # Last date (inclusive). Null = open-ended.
  valid_to: str | None
  item_type: ShiftPremiumItemType
  priority: int
  is_active: bool
  created_at: str
  updated_at: str
  created_by: str | None


class Employee(TypedDict):
  id: str
  company_id: str
  user_id: str
  first_name: str
  last_name: str
  personnummer: str
  personnummer_last4: str
  employment_type: EmploymentType
  # Which BAS wage series the employee books on (employment_type 'employee'
  # only): arbetare 70xx, tjänstemän 72xx. lib/salary/account-mapping.ts.
  personnel_category: PersonnelCategory
  employment_start: str
  employment_end: str | None
  employment_degree: Decimal
  salary_type: SalaryType
  monthly_salary: Decimal | None
  hourly_rate: Decimal | None
  tax_table_number: int | None
  tax_column: int
  tax_municipality: str | None
  jamkning_percentage: Decimal | None
  jamkning_valid_from: str | None
  jamkning_valid_to: str | None
  # Förhöjt skatteavdrag (SFL 11 kap. 22 §), whole kronor per run. Exclusive with extra_tax_percentage.
  extra_tax_amount: int | None
  # Förhöjt skatteavdrag as a requested total percentage of taxable income. Exclusive with extra_tax_amount.
  extra_tax_percentage: Decimal | None
  is_sidoinkomst: bool
  f_skatt_status: FSkattStatus
  f_skatt_verified_at: str | None
  clearing_number: str | None
  bank_account_number: str | None
  vacation_rule: VacationRule
  vacation_days_per_year: int
  vacation_days_saved: int
  semestertillagg_rate: Decimal
  # Kollektivavtal semesterlön rate (0.135 = 13.5 %); null = statutory.
  vacation_pay_rate: Decimal | None
  # Arbetsschema-lite: weekly schedule driving the hourly/daily divisors
  # (173/21 at the defaults). employment_degree keeps prorating base salary;
  # these ONLY drive divisors.
  hours_per_week: Decimal
  workdays_per_week: Decimal
  email: str | None
  phone: str | None
  address_line1: str | None
  postal_code: str | None
  city: str | None
  # Fora uppmärkning (FOK code, e.g. FOK306834); null = not reported to Fora.
  fora_fok_id: str | None
  # The date fora_fok_id applies from; set together with it.
  fora_fok_start_date: str | None
  specification_number: int | None
  vaxa_stod_eligible: bool
  vaxa_stod_start: str | None
  vaxa_stod_end: str | None
  # Dimensions PR8: bag ({sie_dim_no: code}) applied to this employee's P&L
  # cost lines when a salary run is booked. jsonb DEFAULT '{}'. Optional in
  # TS for pre-migration fixtures.
  default_dimensions: NotRequired[dict[str, str]]
  is_active: bool
  created_at: str
  updated_at: str


# An employee as returned by the read surfaces (`/api/salary/employees`,
# `/api/salary/employees/{id}`, `/api/salary/runs/{id}`,
# `/api/salary/runs/{id}/employees/{employeeId}`) and by the v1 REST write
# responses.
#
# `personnummer` is deliberately ABSENT: the column holds AES-256-GCM
# ciphertext, and the display form is carried under the separate, read-only
# `personnummer_masked` key. Returning the mask under the writable key name
# would let a client that reads an object and writes it back post the mask
# into the encrypt path, so the two names never collide by construction.
# Omit<Employee, 'personnummer'> & { personnummer_masked: string }, spelled out.
class EmployeeMasked(TypedDict):
  id: str
  company_id: str
  user_id: str
  first_name: str
  last_name: str
  personnummer_last4: str
  employment_type: EmploymentType
  # Which BAS wage series the employee books on (employment_type 'employee'
  # only): arbetare 70xx, tjänstemän 72xx. lib/salary/account-mapping.ts.
  personnel_category: PersonnelCategory
  employment_start: str
  employment_end: str | None
  employment_degree: Decimal
  salary_type: SalaryType
  monthly_salary: Decimal | None
  hourly_rate: Decimal | None
  tax_table_number: int | None
  tax_column: int
  tax_municipality: str | None
  jamkning_percentage: Decimal | None
  jamkning_valid_from: str | None
  jamkning_valid_to: str | None
  # Förhöjt skatteavdrag (SFL 11 kap. 22 §), whole kronor per run. Exclusive with extra_tax_percentage.
  extra_tax_amount: int | None
  # Förhöjt skatteavdrag as a requested total percentage of taxable income. Exclusive with extra_tax_amount.
  extra_tax_percentage: Decimal | None
  is_sidoinkomst: bool
  f_skatt_status: FSkattStatus
  f_skatt_verified_at: str | None
  clearing_number: str | None
  bank_account_number: str | None
  vacation_rule: VacationRule
  vacation_days_per_year: int
  vacation_days_saved: int
  semestertillagg_rate: Decimal
  # Kollektivavtal semesterlön rate (0.135 = 13.5 %); null = statutory.
  vacation_pay_rate: Decimal | None
  # Arbetsschema-lite: weekly schedule driving the hourly/daily divisors
  # (173/21 at the defaults). employment_degree keeps prorating base salary;
  # these ONLY drive divisors.
  hours_per_week: Decimal
  workdays_per_week: Decimal
  email: str | None
  phone: str | None
  address_line1: str | None
  postal_code: str | None
  city: str | None
  # Fora uppmärkning (FOK code, e.g. FOK306834); null = not reported to Fora.
  fora_fok_id: str | None
  # The date fora_fok_id applies from; set together with it.
  fora_fok_start_date: str | None
  specification_number: int | None
  vaxa_stod_eligible: bool
  vaxa_stod_start: str | None
  vaxa_stod_end: str | None
  # Dimensions PR8: bag ({sie_dim_no: code}) applied to this employee's P&L
  # cost lines when a salary run is booked. jsonb DEFAULT '{}'. Optional in
  # TS for pre-migration fixtures.
  default_dimensions: NotRequired[dict[str, str]]
  is_active: bool
  created_at: str
  updated_at: str
  personnummer_masked: str


class SalaryRun(TypedDict):
  id: str
  company_id: str
  user_id: str
  period_year: int
  period_month: int
  payment_date: str
  # Avvikelseperiod snapshotted at creation; null on both = the pay month.
  deviation_period_start: str | None
  deviation_period_end: str | None
  status: SalaryRunStatus
  voucher_series: str
  total_gross: Decimal
  total_tax: Decimal
  total_net: Decimal
  total_avgifter: Decimal
  total_vacation_accrual: Decimal
  total_employer_cost: Decimal
  salary_entry_id: str | None
  avgifter_entry_id: str | None
  vacation_entry_id: str | None
  agi_generated_at: str | None
  agi_submitted_at: str | None
  payment_file_format: Literal["bg_lb", "pain001"] | None
  payment_file_generated_at: str | None
  # Version of the run's pain.001 (its MsgId and EndToEndIds), raised only by a confirmed new version.
  payment_file_version: NotRequired[int]
  calculation_params: dict[str, Any] | None
  approved_by: str | None
  approved_at: str | None
  paid_at: str | None
  booked_at: str | None
  booked_by: str | None
  notes: str | None
  is_correction: bool
  corrects_run_id: str | None
  # Payslip sections the employee copy was issued with (migration
  # 20260930200000). All null until the payslips first go to employees;
  # written once (lib/salary/payslips/section-snapshot).
  payslip_sections_issued_at: str | None
  payslip_show_employer_cost: bool | None
  payslip_show_breakdown: bool | None
  created_at: str
  updated_at: str
  # Relations
  employees: NotRequired[list["SalaryRunEmployee"]]


class SalaryRunEmployee(TypedDict):
  id: str
  salary_run_id: str
  employee_id: str
  company_id: str
  employment_degree: Decimal
  monthly_salary: Decimal
  salary_type: str
  hours_worked: Decimal | None
  gross_salary: Decimal
  gross_deductions: Decimal
  benefit_values: Decimal
  taxable_income: Decimal
  tax_withheld: Decimal
  # The part of tax_withheld that is the employee's requested förhöjt skatteavdrag (0 when none).
  extra_tax_withheld: Decimal
  tax_withheld_override: Decimal | None
  net_deductions: Decimal
  net_salary: Decimal
  avgifter_rate: Decimal
  avgifter_amount: Decimal
  avgifter_amount_override: Decimal | None
  avgifter_basis: Decimal
  avgifter_basis_override: Decimal | None
  override_reason: str | None
  vacation_accrual: Decimal
  vacation_accrual_avgifter: Decimal
  tax_table_number: int | None
  tax_column: int | None
  tax_table_year: int | None
  sick_days: Decimal
  vab_days: Decimal
  parental_days: Decimal
  # Days off on the payslip's vacation lines, as entered.
  vacation_days_taken: Decimal
  # Paid semesterdagar each of those days off used: 1.25 at four days a
  # week (vacation-net-days.ts). null on rows calculated before 2026-10-12
  # reads as 1.
  vacation_paid_days_per_day_off: Decimal | None
  calculation_breakdown: dict[str, Any] | None
  ytd_gross: Decimal
  ytd_tax: Decimal
  # null = unknown: the cutover opening balance had no historical net
  # (migration 20260919130000); the payslip prints "Underlag saknas".
  ytd_net: Decimal | None
  created_at: str
  updated_at: str
  # Relations
  employee: NotRequired[Employee]
  line_items: NotRequired[list["SalaryLineItem"]]


class SalaryLineItem(TypedDict):
  id: str
  salary_run_employee_id: str
  company_id: str
  item_type: SalaryLineItemType
  description: str
  quantity: Decimal | None
  unit_price: Decimal | None
  amount: Decimal
  is_taxable: bool
  is_avgift_basis: bool
  is_vacation_basis: bool
  is_gross_deduction: bool
  is_net_deduction: bool
  account_number: str | None
  sort_order: int
  # The registered utlägg an expense_reimbursement line repays (#2331).
  source_expense_claim_id: NotRequired[str | None]
  # Engångsskatt percentage (migration 20260919120200); null = taxed by the monthly table.
  one_off_tax_percent: NotRequired[Decimal | None]
  # Engine provenance (migration 20260919120000): 'vacation_compensation' on the
  # semesterersättning row run-calculation derives, 'vacation_pay' on the
  # vacation rows it derives from vacation days taken (migration
  # 20261023142500); null on manual rows.
  calculation_source: NotRequired[Literal["vacation_compensation", "vacation_pay"] | None]
  # Which vacation pool a vacation line draws from (migration 20260919130100);
  # null = paid. Only on item_type 'vacation'.
  vacation_category: NotRequired[Literal["paid", "extra_paid", "saved", "unpaid", "advance"] | None]
  # Origin year (YYYY) of the sparade dagar a 'saved' line consumes; null = oldest first.
  vacation_saved_year: NotRequired[str | None]
  # The benefit a net_deduction_benefit_payment row pays for (employee_benefits
  # benefit_type, migration 20261028030447); null = the payslip's only benefit type.
  benefit_type: NotRequired[Literal["bike", "car", "meals", "housing", "wellness", "other"] | None]
  # A manual semesterersättning row paying semesterlön for rörliga lönedelar
  # with the salary under a central kollektivavtal (migration 20261125180000,
  # lib/salary/variable-vacation-pay.ts); absent before the migration.
  settles_variable_vacation_pay: NotRequired[bool]
  created_at: str
  updated_at: str


# A `pending_operations` row a chat conversation staged and nobody has answered
# yet, as returned by GET /api/agent/conversations/[id] and by the /chat/[id]
# server page.
#
# Approval cards ride on streamed events that are never persisted, so this is
# what lets a resumed thread show its still-open proposal instead of silently
# dropping it. `operation_type` is the bare action name as stored
# ('categorize_transaction'), not the prefixed MCP tool name.
class StoredStagedOperation(TypedDict):
  id: str
  # The proposal's number (PendingOperation.operation_number); absent before the column exists.
  operation_number: NotRequired[int | None]
  operation_type: str
  title: NotRequired[str | None]
  risk_level: NotRequired[str | None]
  preview_data: NotRequired[Any]
  params: NotRequired[dict[str, Any] | None]


# ============================================================
# Körjournal (mileage trips)
# ============================================================
type MileageVehicleType = Literal["own_car", "company_car_fossil", "company_car_electric"]


type MileageTripStatus = Literal["draft", "booked"]


# A `mileage_trips` row: one business trip in the körjournal.
class MileageTrip(TypedDict):
  id: str
  company_id: str
  user_id: str
  employee_id: str | None
  trip_date: str
  vehicle_type: MileageVehicleType
  vehicle_registration: str | None
  odometer_start: int | None
  odometer_end: int | None
  distance_km: Decimal
  from_location: str
  to_location: str
  purpose: str
  visited: str | None
  is_round_trip: bool
  status: MileageTripStatus
  journal_entry_id: str | None
  salary_run_id: str | None
  notes: str | None
  created_via: Literal["manual", "mcp", "import"]
  created_at: str
  updated_at: str


class CreateMileageTripInput(TypedDict):
  trip_date: str
  vehicle_type: NotRequired[MileageVehicleType]
  vehicle_registration: NotRequired[str | None]
  odometer_start: NotRequired[int | None]
  odometer_end: NotRequired[int | None]
  distance_km: Decimal
  from_location: str
  to_location: str
  purpose: str
  visited: NotRequired[str | None]
  is_round_trip: NotRequired[bool]
  employee_id: NotRequired[str | None]
  notes: NotRequired[str | None]
  created_via: NotRequired[Literal["manual", "mcp", "import"]]


# Per-vehicle-type aggregation of draft trips for a period.
class MileagePeriodSummary(TypedDict):
  vehicle_type: MileageVehicleType
  trip_count: int
  total_km: Decimal
  total_mil: Decimal
  rate_per_mil: Decimal
  amount: Decimal
