from fastapi import APIRouter, Depends

from api.accounts.endpoints import router as accounts_router
from api.agent.endpoints import router as agent_router
from api.api_keys.endpoints import router as api_keys_router
from api.arkiv.endpoints import router as arkiv_router
from api.articles.endpoints import router as articles_router
from api.assets.endpoints import router as assets_router
from api.auth.endpoints import router as auth_router
from api.auth.session_gate import api_session_gate
from api.bookkeeping.endpoints import router as bookkeeping_router
from api.bookkeeping.storage_object_endpoints import router as storage_object_router
from api.cash_accounts.endpoints import router as cash_accounts_router
from api.common.endpoints import router as platform_router
from api.companies.endpoints import router as companies_router
from api.corporate.endpoints import router as corporate_router
from api.currency.endpoints import router as currency_router
from api.customers.endpoints import router as customers_router
from api.deadlines.endpoints import router as deadlines_router
from api.dimensions.endpoints import router as dimensions_router
from api.documents import inkorg_endpoints  # noqa: F401 - registers the Inkorg routes on the documents router
from api.documents.endpoints import router as documents_router
from api.events.endpoints import router as events_router
from api.expenses.endpoints import router as expenses_router
from api.integrations.endpoints import router as integrations_router
from api.invoices import autogiro_endpoints as invoice_autogiro_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import book_endpoints as invoice_book_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import case_endpoints as invoice_case_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import collection_endpoints as invoice_collection_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import collections_endpoints as invoice_collections_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import customer_loss_endpoints as invoice_customer_loss_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import detail_reads as invoice_detail_reads  # noqa: F401 - registers on the invoices router
from api.invoices import digital_mailbox_endpoints as invoice_digital_mailbox_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import editor_reads as invoice_editor_reads  # noqa: F401 - registers on the invoices router
from api.invoices import file_endpoints as invoice_file_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import late_interest_endpoints as invoice_late_interest_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import list_reads as invoice_list_reads  # noqa: F401 - registers on the invoices router
from api.invoices import mark_sent_endpoints as invoice_mark_sent_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import payment_endpoints as invoice_payment_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import pdf_endpoints as invoice_pdf_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import peppol_endpoints as invoice_peppol_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import preview_endpoints as invoice_preview_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import recurring_endpoints as invoice_recurring_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import reminder_action_endpoints as invoice_reminder_action_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import reminder_endpoints as invoice_reminder_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import rot_rut_endpoints as invoice_rot_rut_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import self_billed_endpoints as invoice_self_billed_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices import send_endpoints as invoice_send_endpoints  # noqa: F401 - registers on the invoices router
from api.invoices.endpoints import router as invoices_router
from api.kpi.endpoints import router as kpi_router
from api.mcp.endpoints import router as mcp_router
from api.notifications.endpoints import router as notifications_router
from api.open_banking.endpoints import router as open_banking_router
from api.operations.endpoints import api_v1_alias as operations_api_v1_alias
from api.operations.endpoints import router as operations_router
from api.parties.endpoints import router as parties_router
from api.reconciliation.endpoints import router as reconciliation_router
from api.reports import ar_ledger_endpoints as report_ar_ledger_endpoints  # noqa: F401 - registers on the reports router
from api.reports import archive_download as report_archive_download  # noqa: F401 - registers on the reports router
from api.reports import archive_endpoints as report_archive_endpoints  # noqa: F401 - registers on the reports router
from api.reports import balance_endpoints as report_balance_endpoints  # noqa: F401 - registers on the reports router
from api.reports import budget_endpoints as report_budget_endpoints  # noqa: F401 - registers on the reports router
from api.reports import cash_forecast_endpoints as report_cash_forecast_endpoints  # noqa: F401 - registers on the reports router
from api.reports import dimension_cross_endpoints as report_dimension_cross_endpoints  # noqa: F401 - registers on the reports router
from api.reports import dimension_pnl_endpoints as report_dimension_pnl_endpoints  # noqa: F401 - registers on the reports router
from api.reports import filing_endpoints as report_filing_endpoints  # noqa: F401 - registers on the reports router
from api.reports import ink3_endpoints as report_ink3_endpoints  # noqa: F401 - registers on the reports router
from api.reports import ledger_page_endpoints as report_ledger_page_endpoints  # noqa: F401 - registers on the reports router
from api.reports import rc_basis_fix_endpoints as report_rc_basis_fix_endpoints  # noqa: F401 - registers on the reports router
from api.reports import register_endpoints as report_register_endpoints  # noqa: F401 - registers on the reports router
from api.reports import result_endpoints as report_result_endpoints  # noqa: F401 - registers on the reports router
from api.reports import step_items_endpoints as report_step_items_endpoints  # noqa: F401 - registers on the reports router
from api.reports import supplier_ledger_endpoints as report_supplier_ledger_endpoints  # noqa: F401 - registers on the reports router
from api.reports import systemdokumentation_endpoints as report_systemdokumentation_endpoints  # noqa: F401 - registers on the reports router
from api.reports import trial_balance_endpoints as report_trial_balance_endpoints  # noqa: F401 - registers on the reports router
from api.reports import vacation_liability_endpoints as report_vacation_liability_endpoints  # noqa: F401 - registers on the reports router
from api.reports import vat_endpoints as report_vat_endpoints  # noqa: F401 - registers on the reports router
from api.reports import vat_review_endpoints as report_vat_review_endpoints  # noqa: F401 - registers on the reports router
from api.reports.endpoints import router as reports_router
from api.salary.endpoints import router as salary_router
from api.sales_orders.endpoints import router as sales_orders_router
from api.sie import document_endpoints as document_import_endpoints  # noqa: F401 - registers on the import router
from api.sie import import_endpoints as sie_import_endpoints  # noqa: F401 - registers on the import router
from api.sie import parse_endpoints as sie_parse_endpoints  # noqa: F401 - registers on the import router
from api.sie import register_endpoints as register_import_endpoints  # noqa: F401 - registers on the import router
from api.sie.articles import endpoints as article_import_endpoints  # noqa: F401 - registers on the import router
from api.sie.bank_file import endpoints as bank_file_endpoints  # noqa: F401 - registers on the import router
from api.sie.customers import endpoints as customer_import_endpoints  # noqa: F401 - registers on the import router
from api.sie.endpoints import router as sie_router
from api.sie.intake_storage import storage_router as sie_storage_router
from api.sie.opening_balance import endpoints as opening_balance_import_endpoints  # noqa: F401 - registers on the import router
from api.sie.skattekonto_file import endpoints as skattekonto_file_endpoints  # noqa: F401 - registers on the import router
from api.sie.suppliers import endpoints as supplier_import_endpoints  # noqa: F401 - registers on the import router
from api.signing.endpoints import router as signing_router
from api.skatteverket.endpoints import router as skatteverket_router
from api.storage.endpoints import router as storage_router
from api.stripe_payments.endpoints import router as stripe_payments_router
from api.supplier_invoices.endpoints import router as supplier_invoices_router
from api.suppliers.endpoints import router as suppliers_router
from api.tax.endpoints import router as tax_router
from api.teams import page_endpoints as teams_page_endpoints  # noqa: F401 - registers the cockpit page routes on the teams router
from api.teams import task_endpoints as teams_task_endpoints  # noqa: F401 - registers the /byra/tasks routes on the teams router
from api.teams import team_endpoints  # noqa: F401 - registers the /team routes on the teams router
from api.teams.endpoints import router as teams_router
from api.transactions import bank_feed_endpoints as transaction_bank_feed_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import bank_feed_invite_endpoints as transaction_bank_feed_invite_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import batch_endpoints as transaction_batch_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import invoice_match_endpoints as transaction_invoice_match_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import match_endpoints as transaction_match_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import migration_endpoints as transaction_migration_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import page_reads as transaction_page_reads  # noqa: F401 - registers on the transactions router
from api.transactions import records_endpoints as transaction_records_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions import supplier_match_endpoints as transaction_supplier_match_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions.endpoints import router as transactions_router
from api.transactions.payments import endpoints as payment_endpoints  # noqa: F401 - registers on the transactions router
from api.transactions.payments import signing_link_endpoints as payment_signing_link_endpoints  # noqa: F401 - registers on the transactions router
from api.users.endpoints import router as users_router
from api.vat.endpoints import router as vat_router
from api.web_shell.endpoints import router as web_shell_router
from api.webhooks.endpoints import api_v1_alias as webhooks_api_v1_alias
from api.webhooks.endpoints import router as webhooks_router
from api.webshop_orders.endpoints import router as webshop_orders_router
from api.woocommerce.endpoints import router as woocommerce_router
from api.workspace.endpoints import router as workspace_router
from api.zettle.endpoints import router as zettle_router

# The auth session gate's /api branch (src/lib/supabase/middleware.ts) runs in front of every route here.
router = APIRouter(dependencies=[Depends(api_session_gate)])

# Bessel's endpoints under /v1 (auth, MCP connector).
v1_router = APIRouter(prefix="/v1")
v1_router.include_router(auth_router)
v1_router.include_router(mcp_router)
router.include_router(v1_router)

# Accounted's internal routes, at their paths minus /api (PLAN section 1, decision 4).
router.include_router(platform_router)
# The documents and sie-files buckets' signed object URLs (/storage/v1/object/...) before the /storage/{path} proxy catch-all.
router.include_router(storage_object_router)
router.include_router(sie_storage_router)
router.include_router(storage_router)
router.include_router(companies_router)
router.include_router(documents_router)
router.include_router(arkiv_router)
router.include_router(teams_router)
router.include_router(users_router)
router.include_router(api_keys_router)
router.include_router(events_router)
router.include_router(webhooks_router)
router.include_router(webhooks_api_v1_alias)
router.include_router(integrations_router)
router.include_router(web_shell_router)
router.include_router(workspace_router)
router.include_router(accounts_router)
router.include_router(dimensions_router)
router.include_router(currency_router)
router.include_router(bookkeeping_router)
router.include_router(cash_accounts_router)
router.include_router(transactions_router)
router.include_router(open_banking_router)
router.include_router(stripe_payments_router)
router.include_router(webshop_orders_router)
router.include_router(woocommerce_router)
router.include_router(zettle_router)
router.include_router(notifications_router)
router.include_router(reconciliation_router)
router.include_router(customers_router)
router.include_router(suppliers_router)
router.include_router(supplier_invoices_router)
router.include_router(expenses_router)
router.include_router(articles_router)
router.include_router(invoices_router)
router.include_router(sales_orders_router)
router.include_router(parties_router)
router.include_router(salary_router)
router.include_router(assets_router)
router.include_router(skatteverket_router)
router.include_router(deadlines_router)
router.include_router(tax_router)
router.include_router(vat_router)
router.include_router(sie_router)
router.include_router(reports_router)
router.include_router(kpi_router)
router.include_router(corporate_router)
router.include_router(signing_router)
router.include_router(agent_router)
router.include_router(operations_router)
router.include_router(operations_api_v1_alias)
