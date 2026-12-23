"""The K3 component register (src/lib/bokslut/assets/component-service.ts).

Stubs (PLAN 4.10) for the component routes of assets.api.02; closing.api.11 ports the file. The error classes are value
stubs (RULINGS ruling 1), pinned by tests/parity/assets/test_parity_asset_values.py; the functions raise PortStub.
`input_` and `patch` are the parsed bodies of the schemas in api.closing.service: only the keys the caller sent.
"""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_FILE = "src/lib/bokslut/assets/component-service.ts:"

type ComponentReplacementBlock = Literal[
  "later_depreciation_posted",
  "year_depreciated",
  "earlier_year_unposted",
  "not_active",
  "last_component",
  "no_components",
  # A write-down is outstanding on it: reverse that first (ÅRL 4:5).
  "impaired",
]


class AssetComponentNotFoundError(Exception):
  code = "ASSET_COMPONENT_NOT_FOUND"
  name = "AssetComponentNotFoundError"

  def __init__(self) -> None:
    super().__init__("ASSET_COMPONENT_NOT_FOUND")


class AssetComponentReplacementBlockedError(Exception):
  code = "ASSET_COMPONENT_REPLACEMENT_BLOCKED"
  name = "AssetComponentReplacementBlockedError"

  def __init__(self, reason: ComponentReplacementBlock) -> None:
    super().__init__(reason)
    self.reason = reason


async def add_asset_component(session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  """Register a tillkommande component; answers the asset."""
  raise PortStub(_FILE + "addAssetComponent")


async def update_asset_component(session: AsyncSession, company_id: UUID, asset_id: str, component_id: str, patch: dict[str, Any]) -> dict[str, Any]:
  raise PortStub(_FILE + "updateAssetComponent")


async def delete_asset_component(session: AsyncSession, company_id: UUID, asset_id: str, component_id: str) -> dict[str, Any]:
  raise PortStub(_FILE + "deleteAssetComponent")


async def preview_component_replacement(session: AsyncSession, company_id: UUID, asset_id: str, component_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  """{asset, fiscal_period, plan: {lines, component_name, cost, depreciation_to_date, accumulated_cleared,
  carrying_amount, new_component}} (ComponentReplacementPreview)."""
  raise PortStub(_FILE + "previewComponentReplacement")


async def replace_asset_component(
  session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, component_id: str, input_: dict[str, Any]
) -> dict[str, Any]:
  """{asset, entry, new_component_id, plan} (ComponentReplacementResult)."""
  raise PortStub(_FILE + "replaceAssetComponent")
