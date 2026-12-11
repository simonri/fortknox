"""The person's start page, read from the database (port of src/lib/company/start-page-server.ts, ported early by
tenancy.delta.07 for the post-login landing)."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.switches.booking_screen_switch import is_booking_screen_enabled
from api.companies.active_company import ActiveCompanyFacts, get_active_company_id
from api.companies.start_page import DEFAULT_START_PAGE, StartPageContext, StartPagePath, start_page_for, stored_start_pages

log = create_logger("company/start-page")


async def resolve_start_path(session: AsyncSession, user_id: UUID | str, company_id: UUID | str | None = None) -> StartPagePath:
  """The person's start page in a company (api.companies.start_page): `company_id` when the caller just made it the
  active one (the company switch), else the active company. Their stored choice when their role there can open it,
  else '/'. Any failed read answers '/': the start page is a convenience, never a gate, and the pages check the role
  themselves."""
  try:
    async with session.begin_nested():
      # The choice first: most people have none, and then nothing else is read.
      ui_state = (await session.execute(text("SELECT ui_state FROM user_preferences WHERE user_id = :u"), {"u": user_id})).scalar_one_or_none()
      choices = stored_start_pages(ui_state.get("start_page") if isinstance(ui_state, dict) else None)
      if not choices:
        return "/"

      facts = ActiveCompanyFacts()
      active_company_id = str(company_id) if company_id is not None else None
      if active_company_id is None:
        resolved = await get_active_company_id(session, user_id, facts)  # type: ignore[arg-type]
        active_company_id = str(resolved) if resolved else None
      choice = choices.get(active_company_id) if active_company_id else None
      if not active_company_id or not choice or choice == DEFAULT_START_PAGE.id:
        return "/"

      role: str | None = facts.role
      if not role:
        role = (
          await session.execute(
            text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"),
            {"c": active_company_id, "u": user_id},
          )
        ).scalar_one_or_none()

      return start_page_for(
        choices,
        active_company_id,
        StartPageContext(role=role, booking_screen_enabled=is_booking_screen_enabled(active_company_id)),
      ).path
  except Exception as e:
    log.error("start page resolution failed", e)  # noqa: TRY400 - logged as log.error did
    return "/"
