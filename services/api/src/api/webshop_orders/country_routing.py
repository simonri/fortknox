"""The accounts the country presets name (src/lib/webshop-orders/country-routing.ts), ported early by webshops.api.01 for
ensure_accounts. The routing itself and the preset rules are webshops.api.07's."""

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.service import get_revenue_account

# OSS sales (BAS 2026 3106 Försäljning varor till annat EU-land, momspliktig).
OSS_REVENUE_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "oss_sales")
# OSS output VAT (BAS 2026 2670 Utgående moms på försäljning inom EU, OSS).
OSS_VAT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "oss_output_vat")
# Export of goods (BAS 2026 3105 Försäljning varor till land utanför EU, ruta 36).
EXPORT_REVENUE_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "export_goods_sales")

# The services account for each goods account of a sale taxed outside Sweden, from the one treatment-to-account resolver:
# export 3105 (ruta 36) to 3305 (ruta 40), EU 3108 (ruta 35) to 3308 (ruta 39).
SERVICES_ACCOUNT_BY_GOODS_ACCOUNT: dict[str, str] = {
  get_revenue_account(treatment, options={"goods": True}): get_revenue_account(treatment, options={"goods": False})
  for treatment in ("export", "reverse_charge")
}

# The accounts the presets name, and the services accounts an order with nothing to ship books instead of a goods account a
# rule names. The settings route adds a missing one to the chart (ensure_country_preset_accounts).
COUNTRY_PRESET_ACCOUNTS: tuple[str, ...] = (OSS_REVENUE_ACCOUNT, OSS_VAT_ACCOUNT, EXPORT_REVENUE_ACCOUNT, *SERVICES_ACCOUNT_BY_GOODS_ACCOUNT.values())
