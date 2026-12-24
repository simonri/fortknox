/*
 * Port of Accounted's src/components/orders/__tests__/payment-mapping-panels.test.ts (invoicing.delta.06). The three
 * panels are webshops' (webshops.web.01) and still stubs: the suite waits for that chunk (routes/_app/-source-pins.ts
 * ownerAtPin) and runs from then on with no edit here.
 */
import { describe, expect, it } from "vitest";
import { ownerAtPin, subjectSource } from "@/routes/_app/-source-pins";

/** The panel's source on one line: the formatter breaks JSX attributes over lines. */
const read = (rel: string) => subjectSource(rel).replace(/\s+/g, " ");

/**
 * The payment-method mapping is platform-neutral (settings route, booking
 * prefill, bulk sweep and day booking all read webshop_store_settings by
 * platform + store_scope), so every webshop panel offers the form, keyed by
 * the same store scope the sync writes on the orders (crm#1701). The scope
 * helpers themselves (zettleStoreScope, shopifyShopScope: the identity) are
 * tested in each extension's order-sync test; core may not import them.
 */
describe.skipIf(!ownerAtPin("webshops.web.01"))(
  "payment-method mapping form in the webshop settings panels",
  () => {
    it.each([
      [
        "woocommerce",
        "extensions/general/woocommerce/components/WooCommerceSettingsPanel.tsx",
      ],
      [
        "zettle",
        "extensions/general/zettle/components/ZettleSettingsPanel.tsx",
      ],
      [
        "shopify",
        "extensions/general/shopify/components/ShopifySettingsPanel.tsx",
      ],
    ])(
      "%s panel mounts PaymentMethodMappingForm for its own platform",
      (platform, file) => {
        expect(read(file)).toContain(
          `<PaymentMethodMappingForm platform="${platform}"`,
        );
      },
    );

    it("Zettle keys the form by organization_uuid, the scope its sync writes", () => {
      expect(
        read("extensions/general/zettle/components/ZettleSettingsPanel.tsx"),
      ).toContain("storeScope={c.organization_uuid}");
    });

    it("Shopify keys the form by shop_domain, the scope its sync writes", () => {
      expect(
        read("extensions/general/shopify/components/ShopifySettingsPanel.tsx"),
      ).toContain(
        '<PaymentMethodMappingForm platform="shopify" storeScope={c.shop_domain} />',
      );
    });
  },
);
