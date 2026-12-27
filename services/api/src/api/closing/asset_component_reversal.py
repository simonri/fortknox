"""The register's side of a storno of a K3 component replacement voucher or of a nedskrivning
(src/lib/bokslut/assets/component-reversal.ts), called by api.common.composition.reversal_hooks.

The storno of a replacement voucher (commit_asset_component_replacement, K3 17.21A) puts the replaced component's cost and
accumulated depreciation back on the books, so the register shows it active again: its derecognition is cleared, which
guard_asset_components permits only once the voucher is reversed by a posted storno. The component that replaced it stays:
its expenditure is still on the asset account.

A write-down's rows (ÅRL 4:5, K3 27) stop counting the moment its voucher is reversed, so its storno needs no such step."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.closing import repository


class AssetComponentReversalBlockedError(Exception):
  code = "ASSET_COMPONENT_REVERSAL_BLOCKED"
  name = "AssetComponentReversalBlockedError"

  def __init__(self) -> None:
    super().__init__("ASSET_COMPONENT_REVERSAL_BLOCKED")


class AssetValueAdjustmentReversalBlockedError(Exception):
  code = "ASSET_VALUE_ADJUSTMENT_REVERSAL_BLOCKED"
  name = "AssetValueAdjustmentReversalBlockedError"

  def __init__(self) -> None:
    super().__init__("ASSET_VALUE_ADJUSTMENT_REVERSAL_BLOCKED")


@contextmanager
def _failing_as(message: str) -> Iterator[None]:
  try:
    yield
  except DBAPIError as error:
    raise RuntimeError(f"{message}: {pg_error_message(error)}") from error


async def assert_component_replacement_reversible(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str) -> None:
  """Refuses the storno once depreciation for the derecognition year or a later one is posted for the asset: it was
  planned without the replaced component, and bringing that back underneath it would leave its charge for those years out.
  Reverse that depreciation first."""
  with _failing_as("component replacement reversal check failed"):
    blocked = await repository.depreciated_since_replacement(session, UUID(str(company_id)), UUID(str(journal_entry_id)))
  if blocked:
    raise AssetComponentReversalBlockedError()


async def release_components_after_reversal(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str) -> None:
  """The components the reversed voucher took off the books are active again."""
  with _failing_as("component release after reversal failed"):
    await repository.release_replaced_components(session, UUID(str(company_id)), UUID(str(journal_entry_id)))


async def assert_value_adjustment_reversible(session: AsyncSession, company_id: UUID | str, journal_entry_id: UUID | str) -> None:
  """Refuses the storno of a write-down when something later was planned or assessed from the written-down carrying amount:
  depreciation for a later year, a later write-down or reversal, or the disposal. Undo those first, latest first."""
  with _failing_as("write-down reversal check failed"):
    blocked = await repository.value_adjustment_built_upon(session, UUID(str(company_id)), UUID(str(journal_entry_id)))
  if blocked:
    raise AssetValueAdjustmentReversalBlockedError()
