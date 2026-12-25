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

COLLECTIONS_DISABLED = "COLLECTIONS_DISABLED"
"""Start work is switched off for this company (kill switch, pilot list, ladder or delivery flag)."""

COLLECTIONS_NOT_ACTIVE = "COLLECTIONS_NOT_ACTIVE"
"""Start work needs an active connection (and, for delivery and the batch, the company's opt-in)."""

COLLECTIONS_UNAVAILABLE = "COLLECTIONS_UNAVAILABLE"
"""The connection's route has no adapter on this installation (route 'connect' without a connector key)."""

COLLECTIONS_CONNECTION_NOT_FOUND = "COLLECTIONS_CONNECTION_NOT_FOUND"
"""The company has no live connection (none yet, or the last one has ended)."""

COLLECTIONS_APPLICATION_NOT_RECEIVED = "COLLECTIONS_APPLICATION_NOT_RECEIVED"
"""An application failed on the way and the provider still holds nothing of it: the form is handed back."""


class CollectionsError(ConnectorCallError):
  @classmethod
  def from_connector(cls, error: ConnectorCallError) -> Self:
    """CollectionsError.from: the same failure as a collections one (the caller raises it `from` the original)."""
    if isinstance(error, cls):
      return error
    return cls(str(error), code=error.code, retryable=error.retryable, detail=error.detail, status=error.status)
