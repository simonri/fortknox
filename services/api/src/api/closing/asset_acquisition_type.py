"""How an asset came onto the books, assets.acquisition_type (src/lib/bokslut/assets/acquisition-type.ts).

The K2 taxonomy gives each its own row of the note per balance sheet post: Inköp, Rörelseförvärv, Fusion and
Omklassificeringar. An asset that came in by merger or reclassification is registered with the day it came in as its
acquisition date, the depreciation taken over with it as its opening accumulated depreciation, and what remains of its
life from that day as its useful life: the plan runs from the acquisition date over the useful life, so the full life
from the original purchase would spread what is left far too thin.
"""

from collections.abc import Mapping
from typing import Any

from api.common.shared_types import AssetAcquisitionType

ASSET_ACQUISITION_TYPES: tuple[AssetAcquisitionType, ...] = ("purchase", "business_acquisition", "merger", "reclassification")


def asset_acquisition_type(asset: Mapping[str, Any]) -> AssetAcquisitionType:
  """The asset's acquisition type; a row read before the column existed is a purchase."""
  return asset.get("acquisition_type") or "purchase"


def arrives_depreciated(acquisition_type: AssetAcquisitionType) -> bool:
  """Whether an asset that came in this way brings accumulated depreciation with it: a fusion or an omklassificering
  takes over what the asset had been depreciated, a purchase or a rörelseförvärv starts from its price."""
  return acquisition_type in ("merger", "reclassification")
