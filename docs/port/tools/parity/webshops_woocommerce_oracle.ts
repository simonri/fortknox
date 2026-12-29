/**
 * Oracle for webshops.api.03: the store address a merchant types (normalizeStoreUrl) and the currency of an order
 * (resolveOrderCurrency). Recorded by docs/port/tools/parity/record_webshops_woocommerce.py.
 */

import { normalizeStoreUrl } from "@/extensions/general/woocommerce/lib/api-client";
import {
  decodeCurrencyEntities,
  isKnownCurrencyCode,
  resolveOrderCurrency,
} from "@/extensions/general/woocommerce/lib/order-currency";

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
