"""mapping_version: which rule produced a posting's lines, and in which version (port of src/lib/posting/mapping-version.ts).

BFNAR 2013:2 p. 9.16 asks the behandlingshistorik to date changes to automatic booking rules (automatkonteringar); an
event that names its rule source and version lets a reader match a booking to the rules in force when it was made.

  <source>@<version>     e.g. se.category-mapping@bank-proposals.1+a38016f12abc

The source is where the kontering came from. Rule sets that hold for Sweden only carry the se. prefix; a counterparty
template and a mapping rule are the company's own learned or saved data (their ids go into the evidence). Lines a person
wrote or edited name no rule.

The version is the rubric version the producer already records on the verifikat (journal_entries.rubric_version: the
proposal rule revision plus the build), else the build alone (current_app_version), else 'unversioned' (a local build
without a commit id). The rules live in code, so the build identifies them.
"""

from typing import Literal

from api.reports.app_version import current_app_version

type MappingSource = Literal[
  "category",
  "bookingTemplate",
  "counterpartyTemplate",
  "mappingRule",
  "mappingEngine",
  "expenseClaim",
  "mileageAllowance",
  "posDailyTakings",
  "webshopOrder",
  "vatSettlement",
  "taxAccountRules",
  "taxAccountTransfer",
  "assetDepreciation",
  "assetDisposal",
  "assetComponentReplacement",
  "assetValueAdjustment",
  "k3Transition",
  "salaryRun",
  "vacationYearClose",
  "vacationLiabilityRemeasure",
  "supplierInvoice",
  "customerInvoice",
  "supplierPayment",
  "yearEndClosing",
  "openingBalance",
  "resultAppropriation",
  "kontantmetodCutoff",
  "currencyRevaluation",
  "yearEndDispositions",
  "accrualSchedule",
  "yearEndAccruals",
  "contractRevenue",
  "customerPayment",
  "rotRut",
  "reconciliationResidual",
  "vatRcBasisFix",
  "collectionsSettlement",
  "customerLoss",
  "counterpartySetoff",
  "financeLease",
  "capitalEvents",
  "inventoryCount",
]

MAPPING_SOURCES: dict[MappingSource, str] = {
  "category": "se.category-mapping",
  "bookingTemplate": "se.booking-template",
  "counterpartyTemplate": "counterparty-template",
  "mappingRule": "mapping-rule",
  "mappingEngine": "se.mapping-engine",
  "expenseClaim": "se.expense-claim",
  "mileageAllowance": "se.mileage-allowance",
  "posDailyTakings": "se.pos-daily-takings",
  "webshopOrder": "se.webshop-order-lines",
  "vatSettlement": "se.vat-settlement",
  "taxAccountRules": "se.skattekonto-rules",
  "taxAccountTransfer": "se.skattekonto-account-transfer",
  "assetDepreciation": "se.asset-depreciation",
  "assetDisposal": "se.asset-disposal",
  "assetComponentReplacement": "se.asset-component-replacement",
  "assetValueAdjustment": "se.asset-value-adjustment",
  "k3Transition": "se.k3-transition",
  "salaryRun": "se.salary-run",
  "vacationYearClose": "se.vacation-year-close",
  "vacationLiabilityRemeasure": "se.vacation-liability-remeasure",
  "supplierInvoice": "se.supplier-invoice-lines",
  "customerInvoice": "se.customer-invoice-lines",
  "supplierPayment": "se.supplier-payment-lines",
  "yearEndClosing": "se.year-end-closing",
  "openingBalance": "se.opening-balance",
  "resultAppropriation": "se.result-appropriation",
  "kontantmetodCutoff": "se.kontantmetod-cutoff",
  "currencyRevaluation": "se.currency-revaluation",
  "yearEndDispositions": "se.year-end-dispositions",
  "accrualSchedule": "se.accrual-schedule",
  "yearEndAccruals": "se.year-end-accruals",
  "contractRevenue": "se.contract-revenue",
  "customerPayment": "se.customer-payment-lines",
  "rotRut": "se.rot-rut-lines",
  "reconciliationResidual": "se.reconciliation-residual",
  "vatRcBasisFix": "se.vat-rc-basis-fix",
  "collectionsSettlement": "se.collections-settlement-lines",
  "customerLoss": "se.customer-loss-lines",
  "counterpartySetoff": "se.counterparty-setoff-lines",
  "financeLease": "se.finance-lease",
  "capitalEvents": "se.capital-events",
  "inventoryCount": "se.inventory-count",
}


def mapping_version(source: MappingSource, rubric_version: str | None = None) -> str:
  return f"{MAPPING_SOURCES[source]}@{rubric_version or current_app_version() or 'unversioned'}"[:200]
