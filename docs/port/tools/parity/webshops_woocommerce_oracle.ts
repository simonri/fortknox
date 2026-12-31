/**
 * Oracle for webshops.api.03 and .04: the store address a merchant types (normalizeStoreUrl), the currency of an order
 * (resolveOrderCurrency) and the webshop_orders rows of an order and its refunds (lib/order-sync.ts). Recorded by docs/port/tools/parity/record_webshops_woocommerce.py.
 */

import { normalizeStoreUrl } from "@/extensions/general/woocommerce/lib/api-client";
import {
  decodeCurrencyEntities,
  isKnownCurrencyCode,
  resolveOrderCurrency,
} from "@/extensions/general/woocommerce/lib/order-currency";
import {
  mapOrderToWebshopRow,
  mapRefundToWebshopRow,
  orderAmountUnparseable,
  orderRemoves,
} from "@/extensions/general/woocommerce/lib/order-sync";

export function storeUrl(input: string) {
  return normalizeStoreUrl(input);
}

export function orderCurrency(raw: any, storeCurrency: any) {
  return {
    decoded: decodeCurrencyEntities(raw),
    known: isKnownCurrencyCode(raw),
    resolved: resolveOrderCurrency(raw, storeCurrency),
  };
}

const connection = { id: "conn-1", store_name: "Butiken", currency: "SEK" };

export function rows(order: any, refunds: any[]) {
  return {
    unparseable: orderAmountUnparseable(order),
    removes: orderRemoves(order),
    order: mapOrderToWebshopRow(connection, "shop.se/butik", order),
    refunds: refunds.map((refund) =>
      mapRefundToWebshopRow(connection, "shop.se/butik", order, refund),
    ),
  };
}
