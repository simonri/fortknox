"""Package doors: which doors START new work in a package, so that a package switched off (capabilities: off or
winding_down) refuses them with PACKAGE_OFF, while every door that settles, corrects, reads or keeps a register open
keeps working (port of src/lib/modules/package-doors.ts). The operator's rule (Profiles and Suggestions, 2026-10-16):
"off" closes the start paths only; obligations keep running.

Pure data and matchers, no server imports: the route context reads it on every request and must stay light. The gate
itself is api.companies.modules.package_gate.

Every write door of a switchable package is classified here exactly once, as `start` or `continue`. The guard tests
(tests/tenancy/test_package_doors.py, and the MCP server's own for its hand-written tools) fail on a door of a
switchable package that is in neither list, on a stale entry, and on a start door that no gate reaches. A new door
therefore ships with a decision. Doors outside the switchable packages (Bokföring, the platform, the agent, the byrå
tools) are never gated.

What counts as a start: creating a new root record of the package from nothing it already holds open: a new invoice,
quote, order or recurring schedule, a new supplier invoice, a new salary run, a new expense claim or trip, a new asset,
a new bank, till, webshop or mail connection. Not a start: everything done to what already exists (send, book, pay,
credit, correct, match, file, disconnect, delete a draft), the registers the package shares (customers, suppliers,
articles, employees: Utlägg needs employees without Lön), and every read. Each start door names the package it starts,
which may differ from the package its URL sits under (a webshop order invoiced starts a customer invoice).

Keys, spelled as Accounted spells them (its route keys keep the `/api` prefix; a caller matching a Fortknox request
passes `/api` + the Fortknox path, which is Accounted's path minus `/api`):
  - 'POST /api/invoices': a dashboard (session) route, as Accounted's operations/session-route-parity.ts spells it;
    extension routes by their public path ('POST /api/extensions/ext/<id>/...').
  - 'POST /api/v1/companies/:companyId/...': a hand-written v1 endpoint.
  - 'op:<operation id>': an operation (the operations registry): its v1 endpoint, its generated MCP tool and its
    pending type at approval.
  - 'mcp:<tool>': a hand-written MCP tool.
  - 'pending:<type>': a pending operation type a hand-written tool stages, refused at approval while the package is off
    (staged before the switch, approved after).
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from api.companies.modules.packages import PackageId
from api.companies.profiles import SwitchablePackageId


@dataclass(frozen=True, slots=True)
class PackageDoors:
  # Doors that start new work in the package: refused while it is off or winding down.
  start: tuple[str, ...]
  # Every other write door of the package (`continue` in the TS): never refused by a package switch.
  continue_: tuple[str, ...]


# The first path segment after /api/ of a dashboard route, and the package its routes belong to (None: outside the
# switchable packages). Every segment that has a write route is listed, so a new one is placed before it ships (the
# guard test). Extension routes resolve through EXTENSION_PACKAGES instead.
SESSION_SEGMENT_PACKAGES: Mapping[str, SwitchablePackageId | None] = MappingProxyType(
  {
    "invoices": "customer-invoices",
    "customers": "customer-invoices",
    "articles": "customer-invoices",
    "sales-orders": "customer-invoices",
    "rot-rut": "customer-invoices",
    "collections": "customer-invoices",
    "reminders": "customer-invoices",
    "peppol": "customer-invoices",
    "supplier-invoices": "supplier-invoices-and-payments",
    "suppliers": "supplier-invoices-and-payments",
    "payments": "supplier-invoices-and-payments",
    "betala": "supplier-invoices-and-payments",
    "attest": "supplier-invoices-and-payments",
    "salary": "payroll",
    "payslip": "payroll",
    "expense-claims": "expenses",
    "mileage": "expenses",
    "assets": "assets",
    "pos-sales": "pos-and-webshop",
    "webshop-orders": "pos-and-webshop",
    "bank": "bank",
    "koppla": "bank",
    "arkiv": "receipts-and-documents",
    "receipt-hunt": "receipts-and-documents",
    "inkorg": "receipts-and-documents",
    # Kivra and Billo: connecting the company's mailbox starts a mail
    # connection (Kvitton och underlag); activating the company as a sender
    # only enables a delivery channel of documents that already exist.
    "digital-mailboxes": "receipts-and-documents",
    # Outside the switchable packages: Bokföring's own surface, the platform,
    # the agent, the byrå tools and the machine endpoints.
    "account": None,
    "agent": None,
    "agents": None,
    "auth": None,
    "billing": None,
    # The Bolaget registers (aktiebok, roles): Bokföring's package, never switched off.
    "bolaget": None,
    # Starting an aktiebolag: before the company exists, so no package applies.
    "formation": None,
    "bookkeeping": None,
    # Budgets (accounted#134): planning beside the resultatrapport, part of Bokföring.
    "budgets": None,
    "byra": None,
    "calendar": None,
    # Avtal och åtaganden (Bolaget, lib/commitments): registers beside the
    # books that feed the årsredovisning notes, so part of Bokföring.
    "commitments": None,
    "cash-accounts": None,
    "clients": None,
    "community": None,
    "company": None,
    "connect": None,
    "connector": None,
    "deadlines": None,
    "dimensions": None,
    "documents": None,
    "extensions": None,
    "grants": None,
    "import": None,
    "kpi": None,
    "legal": None,
    "log": None,
    "mcp-oauth": None,
    "notices": None,
    "onboarding": None,
    "parties": None,
    "pending-operations": None,
    # The question list (lib/questions): answering, closing and reopening a question.
    "questions": None,
    "reconciliation": None,
    "reports": None,
    "rules": None,
    "sandbox": None,
    "settings": None,
    # BankID signing of archive documents (lib/signing, the ledger kernel): the
    # requests, the signer's link, the member's own signing and the public
    # check of a signed file.
    "signera": None,
    "signing": None,
    "signing-requests": None,
    "skatteverket": None,
    "skills": None,
    "stripe": None,
    "support": None,
    "tax-assessment-notices": None,
    "tax-deadlines": None,
    "team": None,
    "transactions": None,
    "user": None,
    "vat": None,
    "verifiera": None,
    "webhooks": None,
    "packages": None,
  }
)

# The package each first-party extension's routes belong to, by extension id (None: outside the switchable packages).
# Every extension with a write route is listed (the guard test).
EXTENSION_PACKAGES: Mapping[str, SwitchablePackageId | None] = MappingProxyType(
  {
    "enable-banking": "bank",
    "invoice-inbox": "receipts-and-documents",
    "mail": "receipts-and-documents",
    "whatsapp-inbox": "receipts-and-documents",
    "woocommerce": "pos-and-webshop",
    "shopify": "pos-and-webshop",
    "zettle": "pos-and-webshop",
    # A payment provider's feed into the inbox and payment links on invoices:
    # no package of its own.
    "stripe": None,
    "arcim-migration": None,
    "cloud-backup": None,
    "email": None,
    "mcp-server": None,
    "skatteverket": None,
    "tic": None,
  }
)

_BANK = PackageDoors(
  start=(
    "POST /api/bank/open-payments/connections",
    "POST /api/bank/open-payments/invites",
    "POST /api/extensions/ext/enable-banking/connect",
    "op:bank-feed.invite",
    "op:bank-feed.start",
    "mcp:gnubok_connect_bank",
  ),
  continue_=(
    "DELETE /api/bank/open-payments/connections/:id",
    "POST /api/bank/open-payments/connections/:id/poll",
    "POST /api/bank/open-payments/connections/:id/restart",
    "POST /api/bank/open-payments/connections/:id/select",
    "POST /api/bank/open-payments/connections/:id/sync",
    "PATCH /api/bank/connections/:id/ledgers",
    "PATCH /api/extensions/ext/enable-banking/accounts",
    "POST /api/extensions/ext/enable-banking/attach",
    "DELETE /api/extensions/ext/enable-banking/disconnect",
    "POST /api/extensions/ext/enable-banking/sync",
    "POST /api/koppla/:token/connections",
    "DELETE /api/koppla/:token/connections/:id",
    "POST /api/koppla/:token/connections/:id/poll",
    "POST /api/koppla/:token/connections/:id/restart",
    "POST /api/koppla/:token/connections/:id/select",
    "POST /api/koppla/:token/connections/:id/sync",
    "POST /api/koppla/:token/verification/start",
    "POST /api/v1/companies/:companyId/bank-connections/:connectionId/sync",
    "op:bank-feed.disconnect",
    "op:bank-feed.restart",
    "op:bank-feed.select",
    "op:bank-feed.sync",
    "mcp:gnubok_sync_bank",
  ),
)

_CUSTOMER_INVOICES = PackageDoors(
  start=(
    "POST /api/invoices",
    "POST /api/invoices/:id/convert",
    "POST /api/invoices/:id/convert-to-order",
    "POST /api/invoices/late-payment-interest/invoices",
    "POST /api/invoices/recurring",
    "POST /api/invoices/recurring/:id/run",
    "POST /api/invoices/self-billed",
    "POST /api/sales-orders",
    "POST /api/sales-orders/:id/create-invoice",
    "POST /api/webshop-orders/:id/create-invoice",
    "POST /api/v1/companies/:companyId/invoices",
    "POST /api/v1/companies/:companyId/invoices/bulk-create",
    "mcp:gnubok_convert_invoice",
    "mcp:gnubok_create_invoice",
    "mcp:gnubok_create_invoice_from_sales_order",
    "mcp:gnubok_create_recurring_schedule",
    "mcp:gnubok_create_sales_order",
    "mcp:gnubok_register_booked_invoice",
    "pending:convert_invoice",
    "pending:create_invoice",
    "pending:create_invoice_from_sales_order",
    "pending:create_recurring_schedule",
    "pending:create_sales_order",
  ),
  continue_=(
    "POST /api/articles",
    "DELETE /api/articles/:id",
    "PATCH /api/articles/:id",
    # Collections: booking what the provider collected and paid out, and its
    # rebook, all for cases already open on existing invoices.
    "POST /api/collections/payments/:id/book",
    "POST /api/collections/payments/:id/rebook",
    "POST /api/collections/settlements/:id/book",
    "POST /api/collections/settlements/:id/duplicate",
    "POST /api/customers",
    "POST /api/customers/merge",
    "POST /api/customers/merge/undo",
    "DELETE /api/customers/:id",
    "PATCH /api/customers/:id",
    "PATCH /api/customers/:id/collections-exclusion",
    "PATCH /api/customers/:id/reminders-exclusion",
    "DELETE /api/invoices/:id",
    "DELETE /api/invoices/:id/attachments/:documentId",
    "PATCH /api/invoices/:id",
    "POST /api/invoices/:id/attachments",
    # Underlag behind an invoice already there (accounted#42).
    "POST /api/invoices/:id/underlag",
    "DELETE /api/invoices/:id/underlag/:documentId",
    "POST /api/invoices/:id/book",
    "POST /api/invoices/:id/cancel",
    "POST /api/invoices/:id/collection",
    "POST /api/invoices/:id/collection/actions",
    "POST /api/invoices/:id/collection/forwards",
    "POST /api/invoices/:id/collection/possible-payments",
    # Autogiro: the agreement and mandates are registers; a debit file and a
    # report collect or settle invoices already issued.
    "PUT /api/invoices/autogiro/settings",
    "POST /api/invoices/autogiro/mandates",
    "PATCH /api/invoices/autogiro/mandates/:id",
    "POST /api/invoices/autogiro/mandates/:id/cancel",
    "POST /api/invoices/autogiro/debit-files",
    "POST /api/invoices/autogiro/debit-files/:id/withdraw",
    "POST /api/invoices/autogiro/reports",
    "POST /api/invoices/autogiro/settle",
    # A kundförlust decision on an invoice already issued.
    "POST /api/invoices/:id/customer-loss",
    "POST /api/invoices/:id/finalize",
    "POST /api/invoices/:id/link-to-voucher",
    "POST /api/invoices/:id/mark-paid",
    "POST /api/invoices/:id/mark-sent",
    "POST /api/invoices/:id/peppol",
    "POST /api/invoices/:id/peppol/send",
    "POST /api/invoices/:id/digital-mailbox/send",
    "POST /api/invoices/:id/quote-status",
    "POST /api/invoices/:id/refresh-exchange-rate",
    "POST /api/invoices/:id/resend",
    "POST /api/invoices/:id/send",
    "POST /api/invoices/:id/send-payment-confirmation",
    # Ångra kreditering: undoes a credit of an invoice already issued.
    "POST /api/invoices/:id/uncredit",
    "POST /api/invoices/bulk-book",
    "POST /api/invoices/preview-email",
    "POST /api/invoices/preview-pdf",
    "POST /api/reminders/automatic",
    "POST /api/reminders/send",
    "DELETE /api/invoices/recurring/:id",
    "PATCH /api/invoices/recurring/:id",
    "POST /api/rot-rut/beslut/import",
    "POST /api/rot-rut/payout-file",
    "PATCH /api/rot-rut/payout-requests/:id",
    "POST /api/rot-rut/payout-requests/:id/link-voucher",
    "POST /api/rot-rut/payout-requests/:id/reclaim",
    "POST /api/rot-rut/payout-requests/:id/settle",
    "DELETE /api/sales-orders/:id",
    "PATCH /api/sales-orders/:id",
    "POST /api/sales-orders/:id/deliver",
    "POST /api/sales-orders/:id/transition",
    "POST /api/v1/companies/:companyId/customers",
    "DELETE /api/v1/companies/:companyId/customers/:id",
    "PATCH /api/v1/companies/:companyId/customers/:id",
    "POST /api/v1/companies/:companyId/customers/bulk-create",
    "DELETE /api/v1/companies/:companyId/invoices/:id",
    "PATCH /api/v1/companies/:companyId/invoices/:id",
    "POST /api/v1/companies/:companyId/invoices/:id/credit",
    "POST /api/v1/companies/:companyId/invoices/:id/mark-paid",
    "POST /api/v1/companies/:companyId/invoices/:id/mark-sent",
    "POST /api/v1/companies/:companyId/invoices/:id/quote-status",
    "POST /api/v1/companies/:companyId/invoices/:id/send",
    "op:collections.cases.action",
    "op:collections.cases.open",
    "op:collections.payments.book",
    "op:collections.settlements.book",
    "op:customers.merge",
    "op:customers.merge.undo",
    "op:invoices.book",
    "op:invoices.bulk-book",
    "op:invoices.cancel",
    # Links two documents that already exist; creates none.
    "op:invoices.link-credit-note",
    "op:invoices.customer-loss.record",
    # A set-off of two invoices already issued and registered.
    "op:invoices.setoff.book",
    "op:invoices.send-peppol",
    "op:invoices.underlag.attach",
    "op:invoices.underlag.detach",
    "op:peppol.register",
    "op:peppol.request-access",
    "mcp:gnubok_create_article",
    "mcp:gnubok_create_customer",
    "mcp:gnubok_credit_invoice",
    "mcp:gnubok_delete_draft_invoice",
    "mcp:gnubok_generate_rot_rut_file",
    "mcp:gnubok_import_rot_rut_beslut",
    "mcp:gnubok_link_invoice_to_voucher",
    "mcp:gnubok_link_rot_rut_payout_voucher",
    "mcp:gnubok_mark_invoice_as_paid",
    "mcp:gnubok_mark_invoice_as_sent",
    "mcp:gnubok_register_sales_order_delivery",
    "mcp:gnubok_send_invoice",
    "mcp:gnubok_set_quote_status",
    "mcp:gnubok_settle_rot_rut_payout",
    "mcp:gnubok_transition_sales_order",
    "mcp:gnubok_update_article",
    "mcp:gnubok_update_customer",
    "mcp:gnubok_update_invoice",
    "mcp:gnubok_update_recurring_schedule",
  ),
)

_SUPPLIER_INVOICES_AND_PAYMENTS = PackageDoors(
  start=(
    "POST /api/extensions/ext/invoice-inbox/items/:id/convert",
    # The Inkorg's "Redan betald" registers a new supplier invoice and settles it in one step.
    "POST /api/inkorg/items/:id/register-and-settle",
    "POST /api/supplier-invoices",
    "POST /api/v1/companies/:companyId/supplier-invoices",
    "op:inbox-items.convert-to-supplier-invoice",
    "mcp:gnubok_create_supplier_invoice_from_inbox",
    "mcp:gnubok_register_booked_supplier_invoice",
    "pending:create_supplier_invoice_from_inbox",
  ),
  continue_=(
    "POST /api/attest/:token/decision",
    "POST /api/attest/lista/:token/decisions",
    "POST /api/betala/:token/signing",
    "POST /api/betala/:token/signing/:id/poll",
    "POST /api/betala/:token/signing/:id/restart",
    "POST /api/payments/allowance-requests",
    "POST /api/payments/orders",
    "POST /api/payments/orders/:id/cancel",
    "POST /api/payments/orders/:id/resolve",
    "POST /api/payments/orders/approve",
    "POST /api/payments/orders/skattekonto",
    "POST /api/payments/orders/unapprove",
    "POST /api/payments/signing",
    "POST /api/payments/signing-links",
    "DELETE /api/payments/signing-links/:id",
    "POST /api/payments/signing/:id/poll",
    "POST /api/payments/signing/:id/restart",
    "POST /api/payments/signing/:id/second-signature",
    "POST /api/payments/verification",
    "DELETE /api/supplier-invoices/:id",
    "PUT /api/supplier-invoices/:id",
    "POST /api/supplier-invoices/:id/approve",
    "POST /api/supplier-invoices/:id/bank-entered",
    "POST /api/supplier-invoices/:id/book",
    "POST /api/supplier-invoices/:id/credit",
    "PATCH /api/supplier-invoices/:id/items/:itemId",
    "POST /api/supplier-invoices/:id/link-to-voucher",
    "POST /api/supplier-invoices/:id/mark-paid",
    "POST /api/supplier-invoices/:id/payee",
    "POST /api/supplier-invoices/:id/reject",
    "POST /api/supplier-invoices/:id/uncredit",
    "POST /api/supplier-invoices/:id/unlink-voucher",
    "PUT /api/supplier-invoices/attest-policy",
    "PUT /api/supplier-invoices/attest-policy/mail",
    "POST /api/supplier-invoices/attest-policy/substitutes",
    "DELETE /api/supplier-invoices/attest-policy/substitutes/:id",
    "POST /api/supplier-invoices/payment-batches",
    "POST /api/supplier-invoices/payment-batches/:id/cancel",
    "POST /api/supplier-invoices/payment-batches/preview",
    "POST /api/suppliers",
    "DELETE /api/suppliers/:id",
    "PUT /api/suppliers/:id",
    "PATCH /api/v1/companies/:companyId/supplier-invoices/:id",
    "POST /api/v1/companies/:companyId/supplier-invoices/:id/approve",
    "POST /api/v1/companies/:companyId/supplier-invoices/:id/credit",
    "POST /api/v1/companies/:companyId/supplier-invoices/:id/mark-paid",
    "DELETE /api/v1/companies/:companyId/suppliers/:id",
    "POST /api/v1/companies/:companyId/suppliers/bulk-create",
    "op:payment-orders.approve",
    "op:payment-orders.cancel",
    "op:payment-orders.prepare",
    "op:payment-orders.unapprove",
    "op:payment-signing-links.create",
    "op:payments.verification-start",
    "op:supplier-invoices.attest-policy.update",
    "op:supplier-invoices.attest-substitutes.create",
    "op:supplier-invoices.attest-substitutes.delete",
    "op:supplier-invoices.book",
    "op:supplier-invoices.delete",
    "op:supplier-invoices.mark-bank-entered",
    "op:supplier-invoices.reject",
    "op:supplier-invoices.uncredit",
    "op:supplier-invoices.update",
    "op:supplier-invoices.update-item-account",
    "op:supplier-payees.confirm",
    "op:supplier-payment-batches.cancel",
    "op:supplier-payment-batches.create",
    "op:supplier-payment-batches.preview",
    "op:suppliers.archive",
    "op:suppliers.create",
    "op:suppliers.update",
    "mcp:gnubok_approve_supplier_invoice",
    "mcp:gnubok_create_supplier",
    "mcp:gnubok_credit_supplier_invoice",
    "mcp:gnubok_link_supplier_invoice_to_voucher",
  ),
)

_RECEIPTS_AND_DOCUMENTS = PackageDoors(
  start=(
    "POST /api/digital-mailboxes/:provider/receive",
    "POST /api/extensions/ext/mail/oauth/start",
    # A supplier portal is a new way in for underlag, as a connected mailbox is.
    "POST /api/inkorg/portals",
  ),
  continue_=(
    "DELETE /api/digital-mailboxes/:provider/receive",
    "POST /api/digital-mailboxes/:provider/send",
    "DELETE /api/digital-mailboxes/:provider/send",
    "POST /api/digital-mailboxes/:provider/sync",
    "POST /api/arkiv/facts/:id/revert",
    "POST /api/arkiv/findings/:id",
    "PATCH /api/inkorg/portals/:id",
    "DELETE /api/inkorg/portals/:id",
    "POST /api/extensions/ext/invoice-inbox/inbox/rotate",
    # Stopping an earlier address closes a way in; it starts nothing.
    "POST /api/extensions/ext/invoice-inbox/inbox/previous/stop",
    "DELETE /api/extensions/ext/invoice-inbox/items/:id",
    "POST /api/extensions/ext/invoice-inbox/items/:id/book-direct",
    "PATCH /api/extensions/ext/invoice-inbox/items/:id/fields",
    "POST /api/extensions/ext/invoice-inbox/items/:id/match-transaction",
    "PUT /api/extensions/ext/invoice-inbox/items/:id/purchase-category",
    "POST /api/extensions/ext/invoice-inbox/items/:id/retry-extraction",
    "POST /api/extensions/ext/invoice-inbox/items/:id/suggest-booking",
    "POST /api/extensions/ext/invoice-inbox/items/:id/unmatch-transaction",
    "POST /api/extensions/ext/invoice-inbox/items/bulk-book",
    "POST /api/extensions/ext/invoice-inbox/upload",
    "POST /api/extensions/ext/invoice-inbox/upload/complete",
    "POST /api/extensions/ext/invoice-inbox/upload/create",
    # The receipt that came with an invoice lands on the invoice's booking: it starts nothing new.
    "POST /api/inkorg/items/:id/companion",
    # The one click books the item as book-direct does, and registers a
    # supplier invoice only while Leverantörsfakturor is on (its plan reads
    # the switch): it starts nothing a switched-off package would refuse.
    "POST /api/inkorg/items/:id/book",
    # The single removal, once per item: it starts nothing.
    "POST /api/inkorg/items/remove",
    # The removal undone: the item the inbox held comes back.
    "POST /api/inkorg/items/restore",
    "DELETE /api/extensions/ext/mail/connections",
    "POST /api/extensions/ext/whatsapp-inbox/link/default-company",
    "POST /api/extensions/ext/whatsapp-inbox/link/revoke",
    "POST /api/extensions/ext/whatsapp-inbox/link/start",
    "POST /api/extensions/ext/whatsapp-inbox/link/unmute",
    "POST /api/receipt-hunt/run",
    "POST /api/v1/companies/:companyId/inbox-items",
    "POST /api/v1/companies/:companyId/inbox-items/:id/stamp",
    "op:inbox-items.delete",
    "op:inbox-items.match-supplier",
    "op:inbox-items.match-transaction",
    # Putting a deleted item back re-creates what the inbox already held: it starts nothing.
    "op:inbox-items.restore",
    "op:inbox-items.set-purchase-category",
    "op:inbox-items.unmatch-transaction",
    "op:inbox-items.update-extracted-data",
    "mcp:gnubok_bulk_book_inbox_items",
    "mcp:gnubok_complete_document_upload",
    "mcp:gnubok_create_document_upload",
    "mcp:gnubok_propose_fact",
    "mcp:gnubok_resolve_missing",
    "mcp:gnubok_set_inbox_extracted_data",
    "mcp:gnubok_upload_document",
  ),
)

_EXPENSES = PackageDoors(
  start=(
    "POST /api/expense-claims",
    "POST /api/mileage/trips",
    "op:expense-claims.create",
    "mcp:gnubok_log_mileage_trip",
    "pending:log_mileage_trip",
  ),
  continue_=(
    "DELETE /api/expense-claims/:id",
    "POST /api/expense-claims/payouts",
    "POST /api/expense-claims/suggest-template",
    "POST /api/mileage/book",
    "POST /api/mileage/salary-push",
    "DELETE /api/mileage/trips/:id",
    "PATCH /api/mileage/trips/:id",
    "op:expense-claims.delete",
    "op:expense-claims.record-payout",
    "mcp:gnubok_book_mileage_period",
  ),
)

_PAYROLL = PackageDoors(
  start=(
    "POST /api/salary/runs",
    "POST /api/v1/companies/:companyId/salary-runs",
    "mcp:gnubok_create_salary_run",
    "pending:create_salary_run",
  ),
  continue_=(
    "POST /api/salary/employees",
    "DELETE /api/salary/employees/:id",
    "PATCH /api/salary/employees/:id",
    "DELETE /api/salary/employees/:id/absence",
    "POST /api/salary/employees/:id/absence",
    "POST /api/salary/employees/:id/benefits",
    "DELETE /api/salary/employees/:id/benefits/:benefitId",
    "PATCH /api/salary/employees/:id/benefits/:benefitId",
    "PUT /api/salary/employees/:id/opening-balances",
    "POST /api/salary/premium-rules",
    "DELETE /api/salary/premium-rules/:id",
    "PATCH /api/salary/premium-rules/:id",
    "POST /api/salary/employees/:id/recurring-lines",
    "DELETE /api/salary/employees/:id/recurring-lines/:lineId",
    "PATCH /api/salary/employees/:id/recurring-lines/:lineId",
    "DELETE /api/salary/employees/:id/worked-hours",
    "POST /api/salary/employees/:id/worked-hours",
    "POST /api/salary/employees/:id/worked-hours/batch",
    "DELETE /api/salary/runs/:id",
    "PATCH /api/salary/runs/:id",
    "POST /api/salary/runs/:id/approve",
    "POST /api/salary/runs/:id/book",
    "POST /api/salary/runs/:id/calculate",
    "POST /api/salary/runs/:id/correct",
    "POST /api/salary/runs/:id/employees",
    "DELETE /api/salary/runs/:id/employees/:employeeId",
    "PATCH /api/salary/runs/:id/employees/:employeeId",
    "POST /api/salary/runs/:id/employees/:employeeId/expense-claims",
    "POST /api/salary/runs/:id/lines",
    "DELETE /api/salary/runs/:id/lines/:lineId",
    "PATCH /api/salary/runs/:id/lines/:lineId",
    "POST /api/salary/runs/:id/paid",
    "POST /api/salary/runs/:id/payment/pain001",
    "POST /api/salary/runs/:id/payment/pay-via-bank",
    "POST /api/salary/runs/:id/payslips/send",
    "POST /api/salary/runs/:id/revert",
    "POST /api/salary/runs/:id/review",
    "POST /api/salary/runs/:id/unapprove",
    "POST /api/salary/vacation-liability/method",
    "POST /api/salary/vacation-liability/reconcile",
    "POST /api/v1/companies/:companyId/employees",
    "PATCH /api/v1/companies/:companyId/employees/:id",
    "DELETE /api/v1/companies/:companyId/employees/:id/absence",
    "PUT /api/v1/companies/:companyId/employees/:id/absence",
    "PUT /api/v1/companies/:companyId/employees/:id/opening-balances",
    "PUT /api/v1/companies/:companyId/employees/opening-balances",
    "DELETE /api/v1/companies/:companyId/salary-runs/:id",
    "PATCH /api/v1/companies/:companyId/salary-runs/:id",
    "POST /api/v1/companies/:companyId/salary-runs/:id/approve",
    "POST /api/v1/companies/:companyId/salary-runs/:id/book",
    "POST /api/v1/companies/:companyId/salary-runs/:id/calculate",
    "PATCH /api/v1/companies/:companyId/salary-runs/:id/employees/:employeeId",
    "POST /api/v1/companies/:companyId/salary-runs/:id/generate-agi",
    "PATCH /api/v1/companies/:companyId/salary-runs/:id/lines/:lineId",
    "POST /api/v1/companies/:companyId/salary-runs/:id/payment-file",
    "POST /api/v1/companies/:companyId/salary/premium-rules",
    "DELETE /api/v1/companies/:companyId/salary/premium-rules/:id",
    "PATCH /api/v1/companies/:companyId/salary/premium-rules/:id",
    "PATCH /api/v1/companies/:companyId/salary/settings",
    "POST /api/v1/companies/:companyId/salary/vacation-year-close",
    "POST /api/v1/companies/:companyId/salary/vacation-liability/reconcile",
    "op:agi-filings.mark",
    "op:employees.benefits.create",
    "op:employees.benefits.delete",
    "op:employees.benefits.update",
    "op:employees.delete",
    "op:employees.recurring-lines.create",
    "op:employees.recurring-lines.delete",
    "op:employees.recurring-lines.update",
    "op:employees.worked-days.delete",
    "op:employees.worked-days.upsert",
    "op:salary-runs.attach-expense-claims",
    "op:salary-runs.correct",
    "op:salary-runs.employees.add",
    "op:salary-runs.employees.remove",
    "op:salary-runs.lines.create",
    "op:salary-runs.lines.delete",
    "op:salary-runs.mark-paid",
    "op:salary-runs.revert",
    "op:salary-runs.send-payslips",
    "op:salary-runs.unapprove",
    "op:salary.vacation-liability.reconcile",
    "mcp:gnubok_book_salary_run",
    "mcp:gnubok_calculate_salary_run",
    "mcp:gnubok_close_vacation_year",
    "mcp:gnubok_create_employee",
    "mcp:gnubok_delete_absence",
    "mcp:gnubok_generate_agi",
    "mcp:gnubok_register_absence",
    "mcp:gnubok_set_employee_opening_balances",
    "mcp:gnubok_set_run_salary",
    "mcp:gnubok_update_employee",
    "mcp:gnubok_update_payslip_line",
    "mcp:gnubok_update_salary_run",
  ),
)

_ASSETS = PackageDoors(
  start=(
    "POST /api/assets",
    "POST /api/v1/companies/:companyId/assets",
    "mcp:gnubok_create_asset",
    "pending:create_asset",
  ),
  continue_=(
    "DELETE /api/assets/:id",
    "PATCH /api/assets/:id",
    # A building's or vehicle's identification fields (Bolaget): an edit of an existing asset.
    "PATCH /api/assets/:id/identification",
    "POST /api/assets/:id/dispose",
    "POST /api/assets/:id/components",
    "PATCH /api/assets/:id/components/:componentId",
    "DELETE /api/assets/:id/components/:componentId",
    "POST /api/assets/:id/components/:componentId/replace",
    "POST /api/assets/:id/value-adjustments",
    "PUT /api/assets/:id/tax-plan",
    "PUT /api/assets/:id/transition-split",
    "DELETE /api/v1/companies/:companyId/assets/:id",
    "PATCH /api/v1/companies/:companyId/assets/:id",
    "POST /api/v1/companies/:companyId/assets/:id/dispose",
    "mcp:gnubok_delete_asset",
    "mcp:gnubok_dispose_asset",
    "mcp:gnubok_post_annual_depreciation",
    "mcp:gnubok_update_asset",
    "op:assets.value-adjustments.create",
    "op:assets.components.replace",
    "op:assets.tax-plan.set",
    "op:assets.transition-split.set",
  ),
)

_POS_AND_WEBSHOP = PackageDoors(
  start=(
    "POST /api/extensions/ext/shopify/connect",
    "POST /api/extensions/ext/woocommerce/connect",
    "POST /api/extensions/ext/woocommerce/manual-connect",
    "POST /api/extensions/ext/woocommerce/verify-store",
    "POST /api/extensions/ext/zettle/connect",
    "POST /api/pos-sales/connections",
    "op:pos-sales.connect",
  ),
  continue_=(
    "POST /api/extensions/ext/shopify/backfill",
    "DELETE /api/extensions/ext/shopify/disconnect",
    "POST /api/extensions/ext/shopify/sync",
    "POST /api/extensions/ext/shopify/transaction-sync",
    "POST /api/extensions/ext/woocommerce/backfill",
    "DELETE /api/extensions/ext/woocommerce/disconnect",
    "POST /api/extensions/ext/woocommerce/sync",
    "POST /api/extensions/ext/woocommerce/transaction-sync",
    "POST /api/extensions/ext/zettle/backfill",
    "DELETE /api/extensions/ext/zettle/disconnect",
    "POST /api/extensions/ext/zettle/sync",
    "POST /api/extensions/ext/zettle/transaction-sync",
    "POST /api/pos-sales/connections/:id/disconnect",
    "PATCH /api/pos-sales/connections/:id/settings",
    "POST /api/pos-sales/days/:id/book",
    "POST /api/pos-sales/fetch",
    "POST /api/webshop-orders/:id/book",
    "DELETE /api/webshop-orders/:id/mark-booked",
    "POST /api/webshop-orders/:id/mark-booked",
    "POST /api/webshop-orders/:id/underlag",
    "POST /api/webshop-orders/bulk-book",
    # A Kustom settlement report read by hand opens no connection, as a
    # document upload opens no mailbox: it starts nothing that stays open.
    "POST /api/webshop-orders/kustom-settlement",
    "PUT /api/webshop-orders/settings",
    "op:pos-sales.day-book",
    "op:pos-sales.disconnect",
    "op:pos-sales.fetch",
    "op:pos-sales.update-settings",
    "op:webshop-orders.book",
    "op:webshop-orders.book-day",
  ),
)


# Every switchable package's doors.
PACKAGE_DOORS: Mapping[SwitchablePackageId, PackageDoors] = MappingProxyType(
  {
    "bank": _BANK,
    "customer-invoices": _CUSTOMER_INVOICES,
    "supplier-invoices-and-payments": _SUPPLIER_INVOICES_AND_PAYMENTS,
    "receipts-and-documents": _RECEIPTS_AND_DOCUMENTS,
    "expenses": _EXPENSES,
    "payroll": _PAYROLL,
    "assets": _ASSETS,
    "pos-and-webshop": _POS_AND_WEBSHOP,
  }
)

_EXTENSION_ROUTE_PREFIX = "/api/extensions/ext/"


def package_for_session_route(key: str) -> SwitchablePackageId | None:
  """The package a dashboard route key ('POST /api/...') belongs to, or None."""
  path = key[key.find(" ") + 1 :]
  if path.startswith(_EXTENSION_ROUTE_PREFIX):
    return EXTENSION_PACKAGES.get(path[len(_EXTENSION_ROUTE_PREFIX) :].split("/")[0])
  segments = path.split("/")
  return SESSION_SEGMENT_PACKAGES.get(segments[2]) if len(segments) > 2 else None


_START_PACKAGE: dict[str, SwitchablePackageId] = {}
for _package_id, _doors in PACKAGE_DOORS.items():
  for _key in _doors.start:
    _START_PACKAGE[_key] = _package_id


def start_package_for_key(key: str) -> SwitchablePackageId | None:
  """The package a door key starts work in, or None when the door is not a start."""
  return _START_PACKAGE.get(key)


@dataclass(frozen=True, slots=True)
class _RoutePattern:
  method: str
  segments: tuple[str, ...]
  pkg: SwitchablePackageId


_ROUTE_KEY = re.compile(r"^(POST|PUT|PATCH|DELETE) /")

# The start doors that are routes, split for matching a concrete path against them.
_START_ROUTES: tuple[_RoutePattern, ...] = tuple(
  _RoutePattern(key.split(" ")[0], tuple(s for s in key.split(" ")[1].split("/") if s), pkg) for key, pkg in _START_PACKAGE.items() if _ROUTE_KEY.match(key)
)


def _matches(pattern: tuple[str, ...], path: list[str]) -> bool:
  if len(pattern) != len(path):
    return False
  return all(seg.startswith(":") or seg == path[i] for i, seg in enumerate(pattern))


def start_package_for_session_request(method: str, pathname: str) -> SwitchablePackageId | None:
  """The package a request to a dashboard route starts work in, from its method and its concrete path
  (`/api/invoices/abc/convert` matches 'POST /api/invoices/:id/convert'). A static start route wins over a pattern of
  the same shape. None for every route that is not a start, which is nearly all of them: the match is a short in-memory
  scan."""
  path = [s for s in pathname.split("/") if s]
  via_pattern: SwitchablePackageId | None = None
  for route in _START_ROUTES:
    if route.method != method or not _matches(route.segments, path):
      continue
    if all(not seg.startswith(":") for seg in route.segments):
      return route.pkg
    if via_pattern is None:
      via_pattern = route.pkg
  return via_pattern


def start_package_for_v1_endpoint(method: str, path: str, operation: str | None = None) -> SwitchablePackageId | None:
  """The package a v1 endpoint starts work in: by its operation when the endpoint is an operation's door, else by its
  method and path."""
  return (start_package_for_key(f"op:{operation}") if operation else None) or start_package_for_key(f"{method} {path}")


def start_package_for_tool(name: str, operation_id: str | None = None) -> SwitchablePackageId | None:
  """The package an MCP tool starts work in: a hand-written tool by its name, a generated tool by the operation it was
  generated from."""
  return start_package_for_key(f"mcp:{name}") or (start_package_for_key(f"op:{operation_id}") if operation_id else None)


def start_package_for_pending_type(pending_type: str, operation_id: str | None = None) -> SwitchablePackageId | None:
  """The package approving a pending operation of this type starts work in: a hand-written tool's type by name, an
  operation's by the operation."""
  return start_package_for_key(f"pending:{pending_type}") or (start_package_for_key(f"op:{operation_id}") if operation_id else None)


def packages_with_start_doors() -> list[PackageId]:
  """Every package that has at least one start door: all switchable ones (the guard test)."""
  return list(dict.fromkeys(_START_PACKAGE.values()))
