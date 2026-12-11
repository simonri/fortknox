"""What a v1 REST route requires of the calling key (port of src/lib/auth/scopes.ts at f55bc8614).

Each route states it once, in its own endpoint definition (the v1 registry's `scope`, public_api's port of
registerEndpoint and v1OperationHandler), and the v1 wrapper reads it from there on every request. A handler whose route
never registered answers NOT_FOUND to every caller: a missing scope fails closed. The MCP analogue is TOOL_SCOPE_MAP in
api.api_keys.scope_catalog. (Accounted deleted the central endpoint map, V1_ENDPOINT_SCOPES, at f55bc8614.)
"""

from typing import Literal

from api.api_keys.scope_catalog import ApiKeyScope

# A key scope, or 'authenticated' for a route any valid key may call (the key's own grant, GET /api/v1/api-key, must
# answer whatever scopes the key holds: a key that lacks a scope could otherwise never learn which one). A public route
# declares `scope: None` instead.
type V1RequiredScope = ApiKeyScope | Literal["authenticated"]
