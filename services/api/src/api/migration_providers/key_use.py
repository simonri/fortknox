"""Whether a source connection's stored key still has work to do (port of
src/extensions/general/arcim-migration/lib/key-use.ts, ported early by import_export.api.02).

The key a customer hands over for the migration stays stored (sealed) until they remove it, and we only ever read with
it. Data minimisation still says a key nothing needs any more should be offered for removal, so the connections list
asks this. After the wizard, these still read with it: a migration job that has not completed, the hourly pass that
fetches rows for imported invoices without them (the company's newest connection), the opt-in Bokio supplier-invoice
completion and the opt-in nightly top-up from Fortnox. The underlag import reads only when the customer clicks.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt

type ProviderKeyUse = Literal["migration", "invoice_rows", "supplier_rows", "topup", "idle"]


@dataclass(frozen=True, slots=True)
class ProviderKeyUseFacts:
  job_states: Sequence[str]
  imported_without_job: bool
  """A migration from before the job queue: a completed ledger import and records it brought in, with no job row to
  say it finished."""
  invoices_awaiting_rows: bool
  supplier_completion_consent_ids: frozenset[str]
  newest_consent_id: str | None
  """The connection the invoice-row pass reads with."""
  topup_consent_id: str | None = None


def provider_key_use(consent_id: str, facts: ProviderKeyUseFacts) -> ProviderKeyUse:
  if any(state != "completed" for state in facts.job_states):
    return "migration"
  if "completed" not in facts.job_states and not facts.imported_without_job:
    return "migration"
  if consent_id in facts.supplier_completion_consent_ids:
    return "supplier_rows"
  if facts.invoices_awaiting_rows and consent_id == facts.newest_consent_id:
    return "invoice_rows"
  return "topup" if consent_id == facts.topup_consent_id else "idle"


async def read_provider_key_use_facts(
  session: AsyncSession, company_id: str, *, has_completed_sie_import: bool, imported_records: int, newest_consent_id: str | None
) -> ProviderKeyUseFacts:
  """The facts for one company. Raises on a failed read: the caller shows nothing rather than call a key idle that may
  not be. An invoice waits for its rows under the invoice-row pass's own predicate (claim_invoice_completion_work)."""
  jobs = await attempt(session, "SELECT state FROM migration_jobs WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  awaiting = await attempt(
    session,
    """SELECT i.id FROM invoices i
        WHERE i.company_id = CAST(:c AS uuid) AND i.document_type = 'invoice' AND (i.status <> 'draft' OR i.total <> 0)
          AND NOT EXISTS (SELECT 1 FROM invoice_items WHERE invoice_id = i.id) LIMIT 1""",
    {"c": company_id},
  )
  enrolled = await attempt(session, "SELECT consent_id::text FROM bokio_supplier_completion_work WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
  if jobs.error or awaiting.error or enrolled.error:
    raise RuntimeError("PROVIDER_KEY_USE_READ_FAILED")
  return ProviderKeyUseFacts(
    job_states=[str(row["state"]) for row in jobs.rows],
    imported_without_job=has_completed_sie_import and imported_records > 0,
    invoices_awaiting_rows=bool(awaiting.rows),
    supplier_completion_consent_ids=frozenset(row["consent_id"] for row in enrolled.rows if row["consent_id"]),
    newest_consent_id=newest_consent_id,
  )
