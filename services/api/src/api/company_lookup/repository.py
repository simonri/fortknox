"""Company lookup's database access."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.models.closing import ArsredovisningSubmission
from api.models.company_lookup import BolagsverketSubscription
from api.models.integrations_core import ExtensionData
from api.models.tenancy import CompanyMember

_SUBMISSION_COLUMNS = (
  "id",
  "fiscal_period_id",
  "annual_report_version_id",
  "handling_typ",
  "taxonomy_version",
  "entry_point",
  "environment",
  "status",
  "archive_status",
  "undertecknare_namn",
  "undertecknare_epost",
  "sha256_checksumma",
  "kontrollsumma",
  "bolagsverket_url",
  "kontrollera_utfall",
  "error_message",
  "uploaded_at",
  "registered_at",
  "created_at",
  "updated_at",
)
"""What the browser sees of a submission: idnummer is a technical correlation value Bolagsverket does not want shown."""


class BolagsverketRepository:
  def __init__(self, session: AsyncSession, company_id: str) -> None:
    self.session = session
    self.company_id = UUID(company_id)

  async def read_settings(self) -> DbResult:
    """The integration's settings: one JSON blob under 'general/bolagsverket', not under the dispatcher's extension id."""
    c = ExtensionData.__table__.c
    statement = select(c.value).where(c.company_id == self.company_id, c.extension_id == "general/bolagsverket", c.key == "settings")
    return await attempt(self.session, statement)

  async def read_member_role(self, user_id: str) -> DbResult:
    c = CompanyMember.__table__.c
    return await attempt(self.session, select(c.role).where(c.company_id == self.company_id, c.user_id == UUID(user_id)))

  async def list_submissions(self, fiscal_period_id: str | None) -> DbResult:
    c = ArsredovisningSubmission.__table__.c
    statement = select(*(c[name] for name in _SUBMISSION_COLUMNS)).where(c.company_id == self.company_id)
    if fiscal_period_id:
      statement = statement.where(c.fiscal_period_id == UUID(fiscal_period_id))
    return await attempt(self.session, statement.order_by(c.created_at.desc()).limit(50))

  async def subscription_url(self, orgnr: str, environment: str) -> str | None:
    """None on a failed read too, as the TS read `data` only."""
    c = BolagsverketSubscription.__table__.c
    statement = select(c.url).where(c.company_id == self.company_id, c.orgnr == orgnr, c.environment == environment)
    rows = (await attempt(self.session, statement)).rows
    # .maybeSingle(): more than one row is an error, so no data.
    return rows[0]["url"] if len(rows) == 1 else None
