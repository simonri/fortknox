"""Why a connect-time credential probe (test_connection_and_fetch_store_info) failed, and the one thing the merchant should
check for each cause (port of src/extensions/general/woocommerce/lib/probe-failure.ts).

Both connect paths (the wc-auth callback and manual keys) read it, so a store behind a firewall does not look like a
typo'd key, to the merchant or to us (crm#1669)."""

from typing import Any, Literal

from api.woocommerce.api_client import INVALID_STORE_URL_CODE, STORE_FIREWALL_CODE, UNSAFE_STORE_URL_CODE, WooCommerceApiError

WooProbeFailureKind = Literal["firewall", "credentials", "not_found", "redirect", "store_url", "unreachable", "unknown"]
"""firewall: something in front of WooCommerce refused the request (WAF, security plugin). credentials: WooCommerce itself
refused the keys. not_found: no wc/v3 REST API at that address. redirect: the store address answers with a redirect, which
is never followed. store_url: the address is not a public https store. unreachable: network error, timeout or a 5xx."""


def classify_probe_failure(error: BaseException) -> WooProbeFailureKind:
  if not isinstance(error, WooCommerceApiError):
    return "unknown"
  if error.woo_code == STORE_FIREWALL_CODE:
    return "firewall"
  if error.woo_code == UNSAFE_STORE_URL_CODE:
    return "redirect" if error.diagnostics.get("guardReason") == "redirect_blocked" else "store_url"
  if error.woo_code == INVALID_STORE_URL_CODE:
    return "store_url"
  if error.status in (401, 403):
    return "credentials"
  if error.status == 404:
    return "not_found"
  if error.status == 0 or error.status >= 500:
    return "unreachable"
  return "unknown"


# User-facing copy per cause, Swedish first (route `error`) and English (`error_en`).
_MESSAGES: dict[WooProbeFailureKind, dict[str, str]] = {
  "firewall": {
    "sv": "Butikens brandvägg eller ett säkerhetstillägg (till exempel Cloudflare eller Wordfence) stoppade anropet från Fortknox innan det nådde WooCommerce. Släpp igenom anrop till /wp-json/wc/v3/ från Fortknox (User-Agent Fortknox-WooCommerce) och försök igen.",  # noqa: E501
    "en": "The store's firewall or a security plugin (for example Cloudflare or Wordfence) blocked the request from Fortknox before it reached WooCommerce. Allow requests to /wp-json/wc/v3/ from Fortknox (User-Agent Fortknox-WooCommerce) and try again.",  # noqa: E501
  },
  "credentials": {
    "sv": "Butiken godkände inte API-nyckeln. Kontrollera att nyckeln finns kvar i WooCommerce under Inställningar, Avancerat, REST-API och att den har läsbehörighet.",  # noqa: E501
    "en": "The store did not accept the API key. Check that the key still exists in WooCommerce under Settings, Advanced, REST API and that it has read permission.",  # noqa: E501
  },
  "not_found": {
    "sv": "Hittade inget WooCommerce-API på adressen. Kontrollera butikens adress och att WooCommerce är aktiverat.",
    "en": "No WooCommerce API was found at that address. Check the store address and that WooCommerce is active.",
  },
  "redirect": {
    "sv": ("Butikens adress skickar vidare till en annan adress. Ange adressen som butiken faktiskt ligger på, till exempel med eller utan www."),
    "en": "The store address redirects to another address. Enter the address the store actually lives at, for example with or without www.",
  },
  "store_url": {
    "sv": "Butikens adress gick inte att nå. Ange butikens publika https-adress.",
    "en": "The store address could not be reached. Enter the store's public https address.",
  },
  "unreachable": {
    "sv": "Butiken svarade inte. Kontrollera att webbplatsen är uppe och försök igen om en stund.",
    "en": "The store did not respond. Check that the site is up and try again in a while.",
  },
  "unknown": {
    "sv": "Kunde inte ansluta till butiken med de angivna nycklarna. Kontrollera adressen och att nyckeln har läsbehörighet.",
    "en": "Could not connect to the store with the keys provided. Check the address and that the key has read permission.",
  },
}


def probe_failure_message(kind: WooProbeFailureKind) -> dict[str, str]:
  return _MESSAGES[kind]


def probe_failure_log_fields(error: BaseException) -> dict[str, Any]:
  """Log fields for a failed probe: enough to tell a WAF page from a WooCommerce refusal from a dead host without another
  round trip to the merchant. Never the keys or the request URL (it carries the keys in query-string mode)."""
  kind = classify_probe_failure(error)
  if not isinstance(error, WooCommerceApiError):
    return {"kind": kind, "message": str(error)}
  return {"kind": kind, "message": error.message, "status": error.status, "wooCode": error.woo_code, **error.diagnostics}
