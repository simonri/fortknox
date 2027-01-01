"""Imports every module's background jobs, so the worker and the scheduler register their actors and crons.

A module with jobs adds `from api.<module> import jobs as _<module>_jobs  # noqa: F401` here.
"""

from api.agent import jobs as _agent_jobs  # noqa: F401
from api.arkiv import jobs as _arkiv_jobs  # noqa: F401
from api.backup import jobs as _backup_jobs  # noqa: F401
from api.bookkeeping import jobs as _bookkeeping_jobs  # noqa: F401
from api.common import jobs as _common_jobs  # noqa: F401
from api.companies import jobs as _companies_jobs  # noqa: F401
from api.company_lookup import jobs as _company_lookup_jobs  # noqa: F401
from api.customers import jobs as _customers_jobs  # noqa: F401
from api.deadlines import jobs as _deadlines_jobs  # noqa: F401
from api.documents import jobs as _documents_jobs  # noqa: F401
from api.events import jobs as _events_jobs  # noqa: F401
from api.expenses import jobs as _expenses_jobs  # noqa: F401
from api.idempotency import jobs as _idempotency_jobs  # noqa: F401
from api.invoices import jobs as _invoices_jobs  # noqa: F401
from api.migration_providers import jobs as _migration_providers_jobs  # noqa: F401
from api.notifications import jobs as _notifications_jobs  # noqa: F401
from api.open_banking import jobs as _open_banking_jobs  # noqa: F401
from api.parties import jobs as _parties_jobs  # noqa: F401
from api.reports import jobs as _reports_jobs  # noqa: F401
from api.shopify import jobs as _shopify_jobs  # noqa: F401
from api.sie import jobs as _sie_jobs  # noqa: F401
from api.skatteverket import jobs as _skatteverket_jobs  # noqa: F401
from api.stripe_payments import jobs as _stripe_payments_jobs  # noqa: F401
from api.supplier_invoices import jobs as _supplier_invoices_jobs  # noqa: F401
from api.transactions import jobs as _transactions_jobs  # noqa: F401
from api.webhooks import jobs as _webhooks_jobs  # noqa: F401
from api.webshop_orders import jobs as _webshop_orders_jobs  # noqa: F401
from api.whatsapp import jobs as _whatsapp_jobs  # noqa: F401
from api.woocommerce import jobs as _woocommerce_jobs  # noqa: F401

# Last: the placeholders for every cron whose module has not landed yet (PLAN 4.5). An owner deletes its row there.
from api.worker import cron_placeholders as _cron_placeholders  # noqa: F401
from api.zettle import jobs as _zettle_jobs  # noqa: F401
