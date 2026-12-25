"""The error of the collections and delivery ports: the part of src/lib/collections/errors.ts the adapters raise
(invoicing.api.15). invoicing.api.18 adds the ledger's other codes, the provider's display name and the words they are shown
with.

Every adapter (the Connect adapter and the fake) raises CollectionsError with a stable `code`: a contract code from the
service's envelope, one of the connector's adapter-side codes (api.mcp.service), or one of the ledger's own. `detail` is the
service's prose, for logs only.
"""

from typing import Self

from api.mcp.service import ConnectorCallError

COLLECTIONS_NOT_FOUND = "COLLECTIONS_NOT_FOUND"
"""The fake adapter has no such case, delivery or settlement."""


class CollectionsError(ConnectorCallError):
  @classmethod
  def from_connector(cls, error: ConnectorCallError) -> Self:
    """CollectionsError.from: the same failure as a collections one (the caller raises it `from` the original)."""
    if isinstance(error, cls):
      return error
    return cls(str(error), code=error.code, retryable=error.retryable, detail=error.detail, status=error.status)
