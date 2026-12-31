"""WooCommerce "Auth Endpoint" handshake helpers (port of src/extensions/general/woocommerce/lib/connect.ts).

The merchant's browser is sent to {store}/wc-auth/v1/authorize; after they approve, WooCommerce POSTs the generated
consumer key/secret server to server to our callback_url and redirects the browser to return_url. Our oauth_state UUID
rides in the handshake's user_id parameter and comes back in both places, tying callback and return to the pending row.

There is no signature on the callback POST, so possession of the single-use state is the CSRF defense, and authenticity is
proven by probing the STORED store_url with the received keys before staging them: a forged POST would need working read
credentials for the exact store the user asked to connect.

wc-auth never says who approved. All the return leg receives (the success flag and our own state) is in the authorize URL
the initiator holds, so the initiator's browser coming back proves nothing about the store: a store admin who approved a
link someone else generated would connect their store to that someone's company. The store therefore goes live only after
the initiator proves control of it: they type the last KEY_SUFFIX_LENGTH characters of the new consumer key, which
WooCommerce shows only in the store's own admin. POST /verify-store compares them with the staged key under the
initiator's session, records browser_confirmed_at and runs the flip (activate_if_complete). A DB CHECK forbids an active
row without stored keys and that confirmation. Every credential consumer selects status = 'active', so staged keys on a
pending row never sync, and abandoned handshakes are parked with their keys wiped.
"""

import hmac
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import as_service
from api.common.js_error import database_error_fields
from api.common.js_regex import js_re
from api.settings import settings
from api.woocommerce.api_client import WooCredentials
from api.woocommerce.credentials import decrypt_credential
from api.woocommerce.types import KEY_SUFFIX_LENGTH

APP_NAME = "Fortknox"

HANDSHAKE_TTL = timedelta(minutes=15)
"""A pending handshake older than this is dead: the return leg and the proof route refuse it, activate_if_complete will
not flip it, and the nightly cron parks it with its staged keys wiped. The callback leg does NOT refuse it: WooCommerce
turns any non-200 into a store-side error page and deletes the freshly minted key, which would strand a slow but
legitimate approval; staging on a stale row is harmless because a pending row never syncs."""

HANDSHAKE_EXPIRED_MESSAGE = (
  "Anslutningen gick ut innan den slutfördes. Starta om anslutningen och ta bort den oanvända API-nyckeln i butikens WooCommerce-inställningar."
)
HANDSHAKE_EXPIRED_MESSAGE_EN = (
  "The connection timed out before it was completed. Start it again and remove the unused API key in the store's WooCommerce settings."
)

_MASK = js_re(r"[\s*.\u2026]")

# A row that will not complete keeps nothing of the handshake: the state is consumed, and the staged keys and the store
# settings the probe read are wiped.
WIPED_COLUMNS = (
  "oauth_state",
  "consumer_key_encrypted",
  "consumer_secret_encrypted",
  "store_name",
  "currency",
  "prices_include_tax",
  "wc_version",
  "key_permissions",
)
_WIPED = ", ".join(f"{column} = NULL" for column in WIPED_COLUMNS)


def statement_error(error: BaseException) -> dict[str, Any]:
  """A refused statement as PostgREST's `error`: {code, message}."""
  fields = database_error_fields(error)
  return {"code": fields["code"], "message": fields["message"]} if fields else {"code": None, "message": str(error)}


def build_authorize_url(store_url: str, state: str, app_origin: str) -> str:
  """`app_origin`: the trusted application origin the merchant started the connect on (validated by
  resolve_request_app_origin). The BROWSER leg returns there, to the web app's hop page; sessions are per domain, so a
  brand-domain user sent back to the canonical host would hit the initiator check with no session. The server-to-server
  callback goes to the API itself: no session is involved and the store must reach a stable URL."""
  params = {
    "app_name": APP_NAME,
    # Read-only: the feed never writes to the store.
    "scope": "read",
    "user_id": state,
    "return_url": f"{app_origin}/extensions/woocommerce/return",
    "callback_url": f"{settings.API_BASE_URL.removesuffix('/')}/extensions/woocommerce/callback",
  }
  return f"{store_url}/wc-auth/v1/authorize?{urlencode(params)}"


def is_handshake_expired(created_at: datetime, now: datetime | None = None) -> bool:
  return (now or datetime.now(UTC)) - created_at > HANDSHAKE_TTL


def normalize_key_suffix(input_: str) -> str | None:
  """The typed key suffix as it is compared, or None unless exactly KEY_SUFFIX_LENGTH characters remain. The store's admin
  prints the suffix behind a mask that a copy may carry along, so masks and whitespace go; case is ignored because the
  key is lower-case hex."""
  cleaned = _MASK.sub("", input_).lower()
  return cleaned if len(cleaned) == KEY_SUFFIX_LENGTH else None


def key_suffix_matches(consumer_key: str, suffix: str) -> bool:
  """Whether a normalized suffix ends the consumer key, compared in constant time: the proof that the person typing it can
  open the store's admin."""
  return hmac.compare_digest(consumer_key[-KEY_SUFFIX_LENGTH:].lower().encode(), suffix.encode())


async def close_handshake(
  session: AsyncSession, message: str, *, connection_id: Any = None, state: str | None = None, statuses: Sequence[str] = ("pending",)
) -> None:
  """End a handshake that will not complete: status error with the reason shown on the panel, everything else wiped.
  Scoped to a row still in `statuses`, found by its id or its state, so a row that moved on meanwhile is never touched."""
  where, value = ("id", str(connection_id)) if connection_id is not None else ("oauth_state", state)
  async with session.begin_nested():
    await session.execute(
      text(f"""
        UPDATE woocommerce_connections SET status = 'error', error_message = :message, {_WIPED}
        WHERE {where} = CAST(CAST(:value AS text) AS uuid) AND status = ANY(:statuses)
      """),
      {"message": message, "value": value, "statuses": list(statuses)},
    )


async def park_handshake(session: AsyncSession, connection_id: Any, message: str) -> None:
  await close_handshake(session, message, connection_id=connection_id)


@dataclass(frozen=True, slots=True)
class ActivationResult:
  """activated: the row is live (`connection`: id, company_id, user_id, store_url). incomplete: the other signal has not
  landed yet, or the row is no longer pending. conflict: 23505, the store is already actively connected (this or another
  company). failed: any other database error."""

  outcome: Literal["activated", "incomplete", "conflict", "failed"]
  connection: dict[str, Any] | None = None
  error: dict[str, Any] | None = None


async def activate_if_complete(session: AsyncSession, connection_id: Any, now: datetime | None = None) -> ActivationResult:
  """Flip a pending row to active if, and only if, both signals are present: the keys the callback verified and staged,
  and the confirmation the proof route records once the initiator has typed the key's suffix.

  Only the proof route calls this, right after recording the confirmation, and only the server activates a connection
  (the trigger woocommerce_browser_confirmation_server_only). The status = 'pending' scope makes it idempotent and blocks
  replay. The TTL is part of the predicate, not only of the routes that check it first: a proof that
  lands after the handshake expired matches zero rows, and the sweep parks the row."""
  # Seed the order cursor with the connection moment. Orders placed before the merchant connected are already in the books
  # from the bank side, so a first sync that reached further back would only manufacture duplicates (#2631). The state has
  # done its job once both legs have found the row. Feed-only product: the nightly feed starts on by default.
  try:
    async with as_service(session):
      row = (
        (
          await session.execute(
            text("""
              UPDATE woocommerce_connections
              SET status = 'active', connected_at = :at, last_order_synced_at = :at, error_message = NULL, oauth_state = NULL,
                  transaction_sync_enabled = true
              WHERE id = CAST(CAST(:id AS text) AS uuid) AND status = 'pending' AND consumer_key_encrypted IS NOT NULL
                AND consumer_secret_encrypted IS NOT NULL AND browser_confirmed_at IS NOT NULL AND created_at >= :oldest
              RETURNING id, company_id, user_id, store_url
            """),
            {"at": datetime.now(UTC), "id": str(connection_id), "oldest": (now or datetime.now(UTC)) - HANDSHAKE_TTL},
          )
        )
        .mappings()
        .one_or_none()
      )
  except Exception as e:
    error = statement_error(e)
    return ActivationResult("conflict" if error["code"] == "23505" else "failed", error=error)
  if row is None:
    return ActivationResult("incomplete")
  return ActivationResult("activated", connection={**row, "id": str(row["id"]), "company_id": str(row["company_id"]), "user_id": str(row["user_id"])})


@dataclass(frozen=True, slots=True)
class StaleSweep:
  expired: int
  error: dict[str, Any] | None = None


async def expire_stale_handshakes(session: AsyncSession, now: datetime | None = None) -> StaleSweep:
  """Park every pending handshake older than the TTL: status error, staged keys wiped, state consumed. Nothing on a
  pending row can sync, so this is hygiene for encrypted-at-rest secrets rather than a security boundary; running it once
  a night (from the orders cron) is enough."""
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text(f"""
            UPDATE woocommerce_connections SET status = 'error', error_message = :message, {_WIPED}
            WHERE status = 'pending' AND created_at < :oldest RETURNING id
          """),
          {"message": HANDSHAKE_EXPIRED_MESSAGE, "oldest": (now or datetime.now(UTC)) - HANDSHAKE_TTL},
        )
      ).all()
  except Exception as e:
    return StaleSweep(0, statement_error(e))
  return StaleSweep(len(rows))


def credentials_of(connection: Mapping[str, Any]) -> WooCredentials:
  """Decrypted API credentials for an active connection."""
  if not connection["consumer_key_encrypted"] or not connection["consumer_secret_encrypted"]:
    raise ValueError("Connection has no stored credentials")
  return WooCredentials(
    store_url=connection["store_url"],
    consumer_key=decrypt_credential(connection["consumer_key_encrypted"]),
    consumer_secret=decrypt_credential(connection["consumer_secret_encrypted"]),
  )
