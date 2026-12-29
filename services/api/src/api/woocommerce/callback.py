"""POST /extensions/woocommerce/callback: the server-to-server delivery of the wc-auth handshake (port of
src/app/api/extensions/woocommerce/callback/route.ts).

WooCommerce POSTs { key_id, user_id, consumer_key, consumer_secret, key_permissions } here after the merchant approves,
unauthenticated: the single-use oauth_state riding in user_id locates the pending row, and the received keys are verified
against that row's stored store_url before anything is persisted.

This leg has no browser session and says nothing about who approved, so it only STAGES the verified keys on the pending
row. The row becomes active once the initiator has proved control of the store (connect.py).

No TTL refusal here on purpose: WooCommerce treats any non-200 as a failed handshake (deletes the key it just minted and
shows the merchant an error page on the store), so refusing a slow approval here would strand a legitimate merchant."""

import json
from typing import Any

import structlog
from fastapi import Request
from sqlalchemy import text
from starlette.responses import JSONResponse, Response

from api.common.invariants.uuid import is_uuid
from api.integrations.registry import extension_registry
from api.postgres import DBSession
from api.woocommerce import api_client, connect
from api.woocommerce.credentials import encrypt_credential, is_woocommerce_configured
from api.woocommerce.probe_failure import classify_probe_failure, probe_failure_log_fields, probe_failure_message
from api.woocommerce.router import router

log = structlog.get_logger("woocommerce/callback")


def _staged() -> Response:
  """The answer WooCommerce needs to redirect the merchant back (any non-200 deletes the key it just minted). Nothing is
  active yet: the store goes live only after the proof of store control."""
  return JSONResponse({"success": True, "activated": False})


def _string(value: Any) -> str | None:
  return value if isinstance(value, str) else None


@router.post("/extensions/woocommerce/callback", summary="Receive a WooCommerce store's keys", response_model=None)
async def woocommerce_callback(request: Request, session: DBSession) -> Response:
  if not extension_registry.get("woocommerce"):
    return JSONResponse({"error": "WooCommerce extension is not enabled", "code": "EXTENSION_DISABLED"}, status_code=503)
  # The registry does not check the encryption key; without this guard encrypt_credential would raise AFTER the probe,
  # escaping the park path entirely.
  if not is_woocommerce_configured():
    return JSONResponse({"error": "WooCommerce integration is not configured", "code": "NOT_CONFIGURED"}, status_code=503)

  try:
    parsed = json.loads(await request.body())
  except ValueError:
    return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
  body: dict[str, Any] = parsed if isinstance(parsed, dict) else {}

  state = _string(body.get("user_id"))
  consumer_key = _string(body.get("consumer_key"))
  consumer_secret = _string(body.get("consumer_secret"))
  # The state is a UUID we generated; anything else is refused before it reaches the uuid column.
  if state is None or not is_uuid(state) or not consumer_key or not consumer_secret:
    return JSONResponse({"error": "Missing parameters"}, status_code=400)

  rows = (
    (
      await session.execute(
        text("""
          SELECT id, store_url, consumer_key_encrypted FROM woocommerce_connections
          WHERE oauth_state = CAST(CAST(:state AS text) AS uuid) AND status = 'pending'
        """),
        {"state": state},
      )
    )
    .mappings()
    .all()
  )
  if len(rows) != 1:
    log.warning("no pending connection for handshake state", hasRow=bool(rows))
    return JSONResponse({"error": "Unknown or expired state"}, status_code=404)
  pending = rows[0]
  connection_id = str(pending["id"])

  # WooCommerce posts once per approval. A second POST for the same state is a replay of something we already hold: never
  # re-probe or overwrite staged keys on its say-so. It answers 200 like the first, so the status code does not double as
  # an "has the merchant approved yet" oracle for whoever holds the state.
  if pending["consumer_key_encrypted"]:
    log.warning("duplicate handshake callback for a state that already holds keys", connectionId=connection_id)
    return _staged()

  # Authenticity check: the keys must actually work against the store URL the user asked to connect. A forged callback
  # with someone else's (or made-up) keys fails here and never gets stored.
  try:
    store_info = await api_client.test_connection_and_fetch_store_info(
      api_client.WooCredentials(store_url=pending["store_url"], consumer_key=consumer_key, consumer_secret=consumer_secret)
    )
  except Exception as probe_error:
    log.error("credential probe failed during handshake", connectionId=connection_id, **probe_failure_log_fields(probe_error))  # noqa: TRY400 - the TS log.error
    # The panel shows this on the failed row. A cause the merchant can act on (firewall, redirecting address, dead host) is
    # named; a refused key is not theirs to fix here, WooCommerce minted it a second ago.
    kind = classify_probe_failure(probe_error)
    await connect.park_handshake(
      session, connection_id, "Nycklarna kunde inte verifieras mot butiken." if kind in ("credentials", "unknown") else probe_failure_message(kind)["sv"]
    )
    return JSONResponse({"error": "Credential verification failed"}, status_code=502)

  # Stage the verified keys. Status stays pending, and oauth_state stays until activation so the return leg can still find
  # the row. Only into an empty slot: keys once staged are the ones the proof is checked against and the ones that go
  # live, so a concurrent callback for the same state can never swap them.
  try:
    async with session.begin_nested():
      staged = (
        await session.execute(
          text("""
            UPDATE woocommerce_connections
            SET consumer_key_encrypted = :key, consumer_secret_encrypted = :secret, key_permissions = :permissions,
                store_name = :name, currency = :currency, prices_include_tax = :prices_include_tax, wc_version = :wc_version,
                error_message = NULL
            WHERE id = :id AND status = 'pending' AND consumer_key_encrypted IS NULL RETURNING id
          """),
          {
            "key": encrypt_credential(consumer_key),
            "secret": encrypt_credential(consumer_secret),
            "permissions": _string(body.get("key_permissions")),
            "name": store_info.name,
            "currency": store_info.currency,
            "prices_include_tax": store_info.prices_include_tax,
            "wc_version": store_info.wc_version,
            "id": pending["id"],
          },
        )
      ).one_or_none()
  except Exception as stage_error:
    log.error("failed to stage verified credentials", connectionId=connection_id, **connect.statement_error(stage_error))  # noqa: TRY400 - the TS log.error
    return JSONResponse({"error": "Staging failed"}, status_code=500)
  if staged is None:
    # The row left 'pending' between lookup and here (superseded, denied on the return leg, or expired by the sweep), or a
    # concurrent callback staged its keys first. The non-200 makes WooCommerce delete the key it just minted.
    log.error("failed to stage verified credentials", connectionId=connection_id)
    return JSONResponse({"error": "Unknown or expired state"}, status_code=404)
  return _staged()
