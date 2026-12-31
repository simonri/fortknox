"""Company lookup's database access."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.companies.scoping import unscoped
from api.models.auth import BankidEnrichment, BankidIdentity
from api.models.base import Model
from api.models.bookkeeping import FiscalPeriod
from api.models.closing import AnnualReportVersion, ArsredovisningSubmission
from api.models.company_lookup import BolagsverketAvtalAcceptance, BolagsverketSubscription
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

  async def insert(self, row: Model) -> DbResult:
    """The new row's id, or why the database refused it."""
    try:
      async with self.session.begin_nested():
        self.session.add(row)
    except DBAPIError as error:
      return DbResult(rows=[], error=error)
    return DbResult(rows=[{"id": row.id}])  # type: ignore[attr-defined]

  async def avtal_acceptance(self, user_id: str, avtalstext_andrad: str) -> DbResult:
    c = BolagsverketAvtalAcceptance.__table__.c
    return await attempt(
      self.session,
      select(c.id).where(c.company_id == self.company_id, c.user_id == UUID(user_id), c.avtalstext_andrad == avtalstext_andrad),
    )

  async def period_end(self, fiscal_period_id: str) -> DbResult:
    c = FiscalPeriod.__table__.c
    return await attempt(self.session, select(c.period_end).where(c.id == UUID(fiscal_period_id), c.company_id == self.company_id))

  async def latest_submission(
    self, fiscal_period_id: str, *, handling_types: Sequence[str], statuses: Sequence[str], environment: str | None = None
  ) -> DbResult:
    """The newest submission of the period that is one of the handlings and in one of the statuses."""
    c = ArsredovisningSubmission.__table__.c
    statement = select(c.id, c.status, c.annual_report_version_id).where(
      c.company_id == self.company_id,
      c.fiscal_period_id == UUID(fiscal_period_id),
      c.handling_typ.in_(handling_types),
      c.status.in_(statuses),
    )
    if environment is not None:
      statement = statement.where(c.environment == environment)
    return await attempt(self.session, statement.order_by(c.created_at.desc()).limit(1))

  async def submission_by_request_key(self, environment: str, request_key: str) -> DbResult:
    c = ArsredovisningSubmission.__table__.c
    return await attempt(
      self.session,
      select(c.id, c.status).where(c.company_id == self.company_id, c.environment == environment, c.request_key == request_key),
    )

  async def update_submission(self, submission_id: UUID, **values: Any) -> DbResult:
    model = ArsredovisningSubmission
    return await attempt(self.session, update(model).where(model.id == submission_id, model.company_id == self.company_id).values(**values))

  async def move_version(self, version_id: UUID, *, from_status: str, to_status: str) -> DbResult:
    model = AnnualReportVersion
    statement = update(model).where(model.id == version_id, model.company_id == self.company_id, model.status == from_status)
    return await attempt(self.session, statement.values(status=to_status))

  async def submissions_of_message(self, idnummer: Sequence[str], *, fallback_types: Sequence[str], fallback_statuses: Sequence[str]) -> list[dict[str, Any]]:
    """The submissions a händelsemeddelande concerns: those it names by idnummer, or without one the newest of the fallback types and
    statuses. A failed read finds none, as the TS read `data` only."""
    c = ArsredovisningSubmission.__table__.c
    statement = select(c.id, c.status, c.fiscal_period_id, c.user_id, c.company_id, c.annual_report_version_id, c.handling_typ).where(
      c.company_id == self.company_id
    )
    if idnummer:
      statement = statement.where(c.idnummer.in_(idnummer))
    else:
      statement = statement.where(c.handling_typ.in_(fallback_types), c.status.in_(fallback_statuses))
    return (await attempt(self.session, statement.order_by(c.created_at.desc()).limit(len(idnummer) or 1))).rows

  async def subscription(self, orgnr: str, url: str, environment: str) -> dict[str, Any] | None:
    c = BolagsverketSubscription.__table__.c
    statement = select(c.id, c.auth_secret).where(c.company_id == self.company_id, c.orgnr == orgnr, c.url == url, c.environment == environment)
    return (await attempt(self.session, statement)).first

  async def update_subscription(self, subscription_id: UUID, **values: Any) -> DbResult:
    model = BolagsverketSubscription
    return await attempt(self.session, update(model).where(model.id == subscription_id, model.company_id == self.company_id).values(**values))


async def shared_subscription_secret(session: AsyncSession, orgnr: str, url: str, environment: str) -> str | None:
  """The secret any company registered for this orgnr and address."""
  c = BolagsverketSubscription.__table__.c
  statement = select(c.auth_secret).where(c.orgnr == orgnr, c.url == url, c.environment == environment).limit(1)
  async with unscoped(reason="companies that share an orgnr share the secret Bolagsverket signs its deliveries with"):
    row = (await attempt(session, statement)).first
  return row["auth_secret"] if row else None


async def subscriptions_of_orgnr(session: AsyncSession, orgnr: str) -> list[dict[str, Any]]:
  c = BolagsverketSubscription.__table__.c
  async with unscoped(reason="a Bolagsverket delivery names an orgnr, not a company"):
    return (await attempt(session, select(c.company_id, c.auth_secret).where(c.orgnr == orgnr))).rows


async def bankid_links(session: AsyncSession, user_ids: Sequence[UUID]) -> DbResult:
  c = BankidIdentity.__table__.c
  return await attempt(session, select(c.user_id, c.email_verified_at, c.linked_at).where(c.user_id.in_(user_ids)))


async def bankid_register_roles(session: AsyncSession, user_ids: Sequence[UUID]) -> DbResult:
  c = BankidEnrichment.__table__.c
  return await attempt(session, select(c.user_id, c.company_roles, c.updated_at).where(c.user_id.in_(user_ids)))
