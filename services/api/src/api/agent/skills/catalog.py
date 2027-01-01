"""src/lib/agent-skills/catalog.ts: every instruction a company's agents can load. Stubs (PLAN 4.10), needed by agent.api.01
(GET /skills); agent.api.02 ports the file with the workflows and atoms it lists.

A catalogue item is the TS's CatalogSkill as it is sent: slug, name, summary, body, tags, tier, source, active, installations,
and where they apply reviewedAt, itemKind, createdBy, shareStatus, publishedUrl, reviewNote and draft."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_skill_catalog(session: AsyncSession, company_id: UUID, *, with_creators: bool = False) -> list[dict[str, Any]]:
  """loadSkillCatalog. `with_creators` adds who saved each own item, by name (createdBy; the TS's options.creators)."""
  raise PortStub("src/lib/agent-skills/catalog.ts:loadSkillCatalog")


async def load_catalog_skill(
  session: AsyncSession, company_id: UUID, slug: str, *, include_inactive: bool = False, with_creators: bool = False
) -> dict[str, Any] | None:
  """loadCatalogSkill: one item with its body. `include_inactive`: the Skills page may read drafts; an agent never may."""
  raise PortStub("src/lib/agent-skills/catalog.ts:loadCatalogSkill")
