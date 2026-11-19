"""Enable Banking routes (banking.api.01), registered on this module's router by their modules:

GET/POST/DELETE /connect/bank/{path}                 the Enable Banking proxy for self-hosted instances (connect_proxy)
GET             /extensions/enable-banking/callback  the PSD2 OAuth callback and its finalize page (callback)
GET             /bank-connections[...]               the settings panel's and account picker's reads (panel_reads, banking.web.07)

The integration's own routes (/banks, /reusable-sessions, /attach, /connect, /sync, /accounts, /disconnect) are served
by the /extensions/ext dispatcher from api.open_banking.extension (banking.api.03).
"""

from fastapi import APIRouter

router = APIRouter()

from api.open_banking import callback, connect_proxy, panel_reads  # noqa: F401 - registers the routes on `router`
