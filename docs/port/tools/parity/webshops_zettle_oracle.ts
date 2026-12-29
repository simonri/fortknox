/**
 * Oracle for webshops.api.04: the webshop_orders rows of a Zettle purchase (lib/order-sync.ts). Recorded by
 * docs/port/tools/parity/record_webshops_zettle.py.
 */

import {
  mapPurchaseToWebshopRows,
  purchaseTimestampIso,
  unsupportedReason,
} from "@/extensions/general/zettle/lib/order-sync";

const connection = { id: "conn-1", organization_name: "Caféet" };

export function rows(purchase: any) {
  return {
    at: purchaseTimestampIso(purchase),
    unsupported: unsupportedReason(purchase),
    rows: mapPurchaseToWebshopRows(connection, "org-1", purchase),
  };
}
