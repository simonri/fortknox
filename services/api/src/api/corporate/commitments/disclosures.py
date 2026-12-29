"""What the registers say in the årsredovisning (port of src/lib/commitments/disclosures.ts)."""

from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.register_disclosures import RegisterDisclosureTexts
from api.common.commitments_switch import commitments_enabled_for
from api.corporate.commitments import repository
from api.corporate.commitments.note_text import register_note_texts

logger = structlog.get_logger("commitments.disclosures")


async def load_register_note_texts(session: AsyncSession, company_id: UUID, balance_date: str) -> RegisterDisclosureTexts | None:
  """The ställda säkerheter and eventualförpliktelser note texts and the parent of the koncernförhållanden note on a balance date. None
  for a company outside the Bolaget rollout, when nothing is registered, or when the registers cannot be read: the årsredovisning must
  still build from the narrative alone, so a read that failed is logged, never raised."""
  if not commitments_enabled_for(str(company_id)):
    return None
  try:
    async with session.begin_nested():
      securities = await repository.securities(session, company_id)
      group_links = await repository.group_links(session, company_id)
    texts = register_note_texts(securities, group_links, balance_date)
  except Exception as error:
    logger.warning("register note texts not read", company=str(company_id), reason=str(error))
    return None
  return texts if any(texts.values()) else None
