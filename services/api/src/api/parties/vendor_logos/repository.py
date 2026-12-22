"""The vendor_logos table: one row per vendor domain, shared by every company (it names no company)."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.platform import VendorLogo, VendorLogoStatus
from api.parties.vendor_logos.schedule import DueLogo, VendorLogoUpdate


class VendorLogoRepository:
  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  async def queue(self, domains: Sequence[str]) -> None:
    """Insert the domains the table does not hold yet; known rows are left alone."""
    await self.session.execute(insert(VendorLogo).values([{"domain": d} for d in domains]).on_conflict_do_nothing(index_elements=["domain"]))

  async def due(self, now: datetime, limit: int) -> list[DueLogo]:
    rows = await self.session.execute(
      select(VendorLogo.domain, VendorLogo.status, VendorLogo.attempts)
      .where(VendorLogo.next_attempt_at <= now)
      .order_by(VendorLogo.next_attempt_at, VendorLogo.domain)
      .limit(limit)
    )
    return [DueLogo(domain, status, attempts) for domain, status, attempts in rows]

  async def write_state(self, domain: str, state: VendorLogoUpdate) -> None:
    await self.session.execute(update(VendorLogo).where(VendorLogo.domain == domain).values(**state).execution_options(synchronize_session=False))

  async def found_paths(self, domains: Sequence[str]) -> dict[str, str]:
    """domain -> storage path, for the domains with a found icon."""
    rows = await self.session.execute(
      select(VendorLogo.domain, VendorLogo.storage_path).where(VendorLogo.status == VendorLogoStatus.FOUND, VendorLogo.domain.in_(domains))
    )
    return {domain: path for domain, path in rows if path}
