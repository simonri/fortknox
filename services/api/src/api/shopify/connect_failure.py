"""The one sentence the connect route answers when the store probe fails: what Shopify refused and what the merchant changes
there (port of src/extensions/general/shopify/lib/connect-failure.ts). Before PH 161 every failure read "check the address
and that the app has read_orders", which a merchant whose app version already had read_orders could not act on: the store had
never approved that version's new scope."""

from api.shopify.api_client import ShopifyConnectError


def connect_failure_status(error: Exception) -> int:
  """Status for the connect route: 502 when Shopify could not be reached, else 400."""
  return 502 if isinstance(error, ShopifyConnectError) and error.kind == "unreachable" else 400


_APPROVE_ON_STORE = "En behörighet som läggs till i en ny appversion gäller först när ändringen har godkänts på butiken: öppna appen i butikens Shopify-admin och godkänn de nya behörigheterna, eller avinstallera appen och installera den igen från Dev Dashboard."  # noqa: E501


def connect_failure_message(error: Exception, shop_domain: str) -> str:
  if not isinstance(error, ShopifyConnectError):
    return "Kunde inte ansluta till butiken med de angivna uppgifterna. Kontrollera adressen och att appen har behörigheten read_orders."
  match error.kind:
    case "app_not_installed":
      return f"Appen är inte installerad i butiken {shop_domain}. Öppna appen i Shopifys Dev Dashboard, välj Install app och installera den i just den butiken. Försök sedan ansluta igen."  # noqa: E501
    case "other_organization":
      return f"Shopify låter inte appen ansluta till butiken {shop_domain} eftersom appen och butiken hör till olika organisationer i Shopify. Skapa appen i Dev Dashboard för den organisation som äger butiken och använd den appens klient-ID och klienthemlighet."  # noqa: E501
    case "credentials_rejected":
      return f"Shopify godtog inte klient-ID och klienthemlighet för butiken {shop_domain}. Kontrollera att adressen är butikens myshopify.com-adress och att båda uppgifterna är kopierade från samma app i Dev Dashboard."  # noqa: E501
    case "orders_scope_not_granted":
      granted = error.granted_scopes or []
      current = f"Godkänt på butiken nu: {', '.join(granted)}." if granted else "Butiken har inte godkänt någon behörighet för appen."
      return f"Butiken {shop_domain} har inte godkänt behörigheten read_orders för appen. {current} {_APPROVE_ON_STORE} Försök sedan ansluta igen."
    case "orders_protected_data":
      return f"Appen har behörigheten read_orders i butiken {shop_domain}, men Shopify nekar ändå åtkomst till ordrarna. Ordrar räknas som skyddad kunddata: ge appen Protected customer data access i Dev Dashboard, släpp en ny version och godkänn den på butiken. Försök sedan ansluta igen."  # noqa: E501
    case "orders_access_denied":
      return f"Shopify nekar appen åtkomst till ordrarna i butiken {shop_domain}. Kontrollera att appens aktiva version har behörigheten read_orders och att den är godkänd på butiken. {_APPROVE_ON_STORE}"  # noqa: E501
    case "unreachable":
      return f"Kunde inte nå butiken {shop_domain} hos Shopify just nu. Kontrollera adressen och försök igen om en stund."
