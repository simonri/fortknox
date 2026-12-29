/**
 * Oracle for webshops.api.02: the webshop_orders rows of a Shopify order and its refunds
 * (extensions/general/shopify/lib/order-sync.ts). Recorded by docs/port/tools/parity/record_webshops_shopify.py.
 */

import {
  mapOrderToWebshopRow,
  mapRefundToWebshopRow,
  orderAmountUnparseable,
} from "@/extensions/general/shopify/lib/order-sync";

const connection = { id: "conn-1", shop_name: "Butiken" };

export function shopifyRows(order: any) {
  return {
    unparseable: orderAmountUnparseable(order),
    order: mapOrderToWebshopRow(connection, "minbutik.myshopify.com", order),
    refunds: order.refunds.map((refund: any) =>
      mapRefundToWebshopRow(
        connection,
        "minbutik.myshopify.com",
        order,
        refund,
      ),
    ),
  };
}
