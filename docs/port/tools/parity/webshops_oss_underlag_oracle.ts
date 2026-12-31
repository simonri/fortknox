/**
 * Oracle for webshops.api.08: the OSS underlag of a quarter from its verifikat, orders, chart and ECB rates
 * (lib/webshop-orders/oss-underlag.ts). Recorded by docs/port/tools/parity/record_webshops_oss_underlag.py.
 */

import {
  classifyOssBookings,
  finalizeOssUnderlag,
  ossAccountsOf,
  ossRateNeeds,
} from "@/lib/webshop-orders/oss-underlag";

export function ossUnderlag(input: any) {
  const vatAccounts = new Set<string>(input.vatAccounts);
  const classification = classifyOssBookings({
    ...input,
    revenueAccounts: new Set(input.revenueAccounts),
    vatAccounts,
    parentBookingDates: new Map(input.parentBookingDates),
    accountCountries: new Map(input.accountCountries),
    linkedEntryDates: new Map(input.linkedEntryDates),
    releasedEntryIds: new Set(input.releasedEntryIds),
  });
  const accounts = ossAccountsOf({
    ...input.chart,
    ossVatAccounts: vatAccounts,
    accountsWithoutCountry: classification.accountsWithoutCountry,
  });
  return {
    needs: ossRateNeeds(classification, input.quarter),
    accountsWithoutCountry: classification.accountsWithoutCountry,
    underlag: finalizeOssUnderlag(
      input.quarter,
      classification,
      new Map(input.rates),
      accounts,
    ),
  };
}
