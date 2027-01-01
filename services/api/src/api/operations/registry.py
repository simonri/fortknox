"""Every operation served through the machine doors (port of src/lib/operations/registry.ts; see api.operations.types). Adding one here is
what makes it reachable over MCP and through the staged approval path; its v1 route makes it reachable over REST.
tests/operations/test_operation_contract.py fails until the data tables it needs (scope catalogue, risk tiers, approval vocabulary) know
about it.

A module's operations join CORE_OPERATIONS, or their switch's entry in _SWITCHED, when their chunk ports them (agent.api.09 to .23), in
Accounted's order: tests/parity/agent/test_parity_agent_api09_part2.py fails for an operation that is defined and not listed here, or out
of order.
"""

from collections.abc import Callable

from api.common.switches._env import Env
from api.common.switches.bolaget_switch import bolaget_registers_configured, bolaget_rollout
from api.common.switches.commitments_switch import commitments_rollout_configured
from api.common.switches.counterparty_setoff_switch import counterparty_setoff_enabled
from api.common.switches.customer_loss_switch import customer_loss_enabled
from api.common.switches.loss_carryforward_switch import loss_carryforward_discoverable
from api.common.switches.stock_count_switch import stock_count_configured
from api.invoices.collections_flags import read_collections_env
from api.operations.accounts import ACCOUNT_OPERATIONS
from api.operations.arsredovisning import ARSREDOVISNING_OPERATIONS
from api.operations.cash_accounts import CASH_ACCOUNT_OPERATIONS
from api.operations.company_settings import COMPANY_SETTINGS_OPERATIONS
from api.operations.dimension_retag import DIMENSION_RETAG_OPERATIONS
from api.operations.dimension_rules import DIMENSION_RULE_OPERATIONS
from api.operations.dimensions import DIMENSION_OPERATIONS
from api.operations.documents import DOCUMENT_OPERATIONS
from api.operations.expense_claims import EXPENSE_CLAIM_OPERATIONS
from api.operations.filing_reports import FILING_REPORT_OPERATIONS
from api.operations.fiscal_periods import FISCAL_PERIOD_OPERATIONS
from api.operations.imports import IMPORT_OPERATIONS
from api.operations.inbox_items import INBOX_ITEM_OPERATIONS
from api.operations.inbox_matches import INBOX_MATCH_OPERATIONS
from api.operations.inbox_purchase_category import INBOX_ITEMS_SET_PURCHASE_CATEGORY
from api.operations.invoice_booking import INVOICE_BOOKING_OPERATIONS
from api.operations.journal_entries import JOURNAL_ENTRY_OPERATIONS
from api.operations.opening_balances import OPENING_BALANCE_OPERATIONS
from api.operations.peppol import PEPPOL_OPERATIONS
from api.operations.salary_employee_setup import EMPLOYEE_SETUP_OPERATIONS
from api.operations.salary_payment_files import SALARY_PAYMENT_FILE_OPERATIONS
from api.operations.salary_run_lifecycle import SALARY_RUN_LIFECYCLE_OPERATIONS
from api.operations.salary_run_structure import SALARY_RUN_STRUCTURE_OPERATIONS
from api.operations.skattekonto_file import SKATTEKONTO_FILE_OPERATIONS
from api.operations.skatteverket_helpers import SKATTEVERKET_HELPER_OPERATIONS
from api.operations.supplier_invoice_actions import SUPPLIER_INVOICE_ACTION_OPERATIONS
from api.operations.supplier_payment_batches import SUPPLIER_PAYMENT_BATCH_OPERATIONS
from api.operations.transactions import TRANSACTION_OPERATIONS
from api.operations.types import Operation
from api.operations.vat_filings import VAT_FILING_OPERATIONS
from api.operations.vat_settlement import VAT_SETTLEMENT_OPERATIONS

CORE_OPERATIONS: tuple[Operation, ...] = (
  *DIMENSION_OPERATIONS,
  *DIMENSION_RULE_OPERATIONS,
  # The retag write is v1 only: MCP has gnubok_tag_journal_lines over the same service.
  *DIMENSION_RETAG_OPERATIONS,
  *ACCOUNT_OPERATIONS,
  *COMPANY_SETTINGS_OPERATIONS,
  *CASH_ACCOUNT_OPERATIONS,
  *FISCAL_PERIOD_OPERATIONS,
  *OPENING_BALANCE_OPERATIONS,
  *SALARY_RUN_LIFECYCLE_OPERATIONS,
  # MCP only: the v1 doors are the hand-written salary-run routes.
  *SALARY_RUN_STRUCTURE_OPERATIONS,
  # MCP only, metadata only: no door builds or hands over a file.
  *SALARY_PAYMENT_FILE_OPERATIONS,
  # MCP only: the v1 doors are the hand-written employee routes.
  *EMPLOYEE_SETUP_OPERATIONS,
  *INVOICE_BOOKING_OPERATIONS,
  *PEPPOL_OPERATIONS,
  # The header change is MCP only (its v1 door is the hand-written PATCH), the bank mark v1 only.
  *SUPPLIER_INVOICE_ACTION_OPERATIONS,
  *EXPENSE_CLAIM_OPERATIONS,
  # The file download is v1 only.
  *SUPPLIER_PAYMENT_BATCH_OPERATIONS,
  *DOCUMENT_OPERATIONS,
  *INBOX_ITEM_OPERATIONS,
  *INBOX_MATCH_OPERATIONS,
  INBOX_ITEMS_SET_PURCHASE_CATEGORY,
  *TRANSACTION_OPERATIONS,
  *IMPORT_OPERATIONS,
  *SKATTEKONTO_FILE_OPERATIONS,
  *JOURNAL_ENTRY_OPERATIONS,
  *FILING_REPORT_OPERATIONS,
  *VAT_SETTLEMENT_OPERATIONS,
  # MCP only: the v1 doors are the hand-written filings route.
  *VAT_FILING_OPERATIONS,
  *ARSREDOVISNING_OPERATIONS,
  *SKATTEVERKET_HELPER_OPERATIONS,
)


def _collections_enabled(env: Env | None) -> bool:
  return read_collections_env(env)["enabled"]


def _bolaget_configured(env: Env | None) -> bool:
  return bool(bolaget_rollout(env))


_SWITCHED: tuple[tuple[Callable[[Env | None], bool], tuple[Operation, ...]], ...] = (
  # Nothing about a feature is discoverable while it is dark. Each run still checks its company.
  (_collections_enabled, ()),  # collections.ts (agent.api.19)
  (customer_loss_enabled, ()),  # customer-loss.ts (agent.api.19)
  (counterparty_setoff_enabled, ()),  # counterparty-setoff.ts (agent.api.19)
  (bolaget_registers_configured, ()),  # bolaget.ts (agent.api.18)
  (_bolaget_configured, ()),  # bolaget-capital.ts, bolaget-owner-tax.ts (agent.api.18), corporate-meetings.ts (agent.api.19)
  (commitments_rollout_configured, ()),  # commitments.ts (agent.api.19)
  (loss_carryforward_discoverable, ()),  # tax-loss-carryforwards.ts (agent.api.23)
  (stock_count_configured, ()),  # inventory-counts.ts (agent.api.21)
)

ALL_OPERATIONS: tuple[Operation, ...] = (*CORE_OPERATIONS, *(operation for _, operations in _SWITCHED for operation in operations))
"""Every operation defined, discoverable or not: an operation staged while its feature was on still commits, by its pending type."""


def served_operations(env: Env | None = None) -> tuple[Operation, ...]:
  return (*CORE_OPERATIONS, *(operation for is_on, operations in _SWITCHED if is_on(env) for operation in operations))


OPERATIONS = served_operations()
"""The operations the machine doors serve (MCP tools, the search index): a dark feature's only while its switch is set at startup."""

_BY_PENDING_TYPE: dict[str, Operation] = {
  operation.mcp.stage.pending_type: operation for operation in ALL_OPERATIONS if operation.mcp is not None and operation.mcp.stage is not None
}


def operation_for_pending_type(pending_type: str) -> Operation | None:
  """The operation an approved pending operation of this type runs, if any."""
  return _BY_PENDING_TYPE.get(pending_type)
