/**
 * Oracle for webshops.api.08: the advisories an agent reads before booking a webshop order, in both languages
 * (webshopOrderWarnings in lib/webshop-orders/service.ts). Recorded by docs/port/tools/parity/record_webshops_service.py.
 */

import * as service from "@/lib/webshop-orders/service";

export function orderWarnings(order: any, settings: any) {
  return service.webshopOrderWarnings(order, settings);
}
