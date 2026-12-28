// Port of the invoice editor's half of Accounted's src/lib/invoices/__tests__/delivery-address.test.ts (invoicing.api.23). The
// write schemas, the PDF and Peppol are the API's: services/api/src/api/tests/invoicing/test_delivery_address.py. Every name and
// address is made up.
import { describe, expect, it } from "vitest";
import {
  DELIVERY_ADDRESS_MAX_LENGTH,
  deliveryAddressFormValues,
  deliveryAddressLines,
  EMPTY_DELIVERY_ADDRESS_FORM,
  InvoiceDeliveryAddressSchema,
  normalizeDeliveryAddress,
} from "./delivery-address";
import { buildInvoiceWritePayload } from "./editor-payload";

const ADDRESS = {
  name: "Exempelbutiken Centrum",
  address_line1: "Provgatan 12",
  address_line2: "Lastkaj 3",
  postal_code: "111 22",
  city: "Exempelstad",
  country: "se",
};

/** The delivery address the editor sends for these fields. */
function sent(delivery_address: typeof EMPTY_DELIVERY_ADDRESS_FORM) {
  const form = {
    customer_id: "11111111-1111-4111-8111-111111111111",
    invoice_date: "2026-10-30",
    due_date: "2026-11-29",
    currency: "SEK",
    items: [
      {
        description: "Varor",
        quantity: 1,
        unit: "st",
        unit_price: 100,
        vat_rate: 25,
        deduction_type: null,
      },
    ],
    delivery_address,
  };
  return buildInvoiceWritePayload(form, { oreRounding: false, defaultDims: {} })
    .delivery_address;
}

describe("the delivery address shape", () => {
  it("trims, upper-cases the country and reads empty parts as unset", () => {
    expect(
      InvoiceDeliveryAddressSchema.parse({
        ...ADDRESS,
        name: "  Exempelbutiken Centrum ",
        address_line2: "",
      }),
    ).toEqual({ ...ADDRESS, address_line2: null, country: "SE" });
  });

  it("reads an address with nothing in it as none", () => {
    expect(InvoiceDeliveryAddressSchema.parse({})).toBeNull();
    expect(InvoiceDeliveryAddressSchema.parse({ country: "DE" })).toBeNull();
    expect(normalizeDeliveryAddress("Provgatan 12")).toBeNull();
  });

  it("refuses an unknown key and a country that is not an ISO code", () => {
    for (const change of [
      { street: "x" },
      { country: "Sverige" },
      { country: "QQ" },
    ]) {
      expect(
        InvoiceDeliveryAddressSchema.safeParse({ ...ADDRESS, ...change })
          .success,
      ).toBe(false);
    }
  });

  it("prints name, street, postal line and a foreign country only", () => {
    expect(deliveryAddressLines(ADDRESS)).toEqual([
      "Exempelbutiken Centrum",
      "Provgatan 12",
      "Lastkaj 3",
      "111 22 Exempelstad",
    ]);
    expect(
      deliveryAddressLines(
        { ...ADDRESS, country: "DE" },
        "SE",
        () => "Tyskland",
      ),
    ).toContain("Tyskland");
    expect(deliveryAddressLines(null)).toEqual([]);
  });
});

describe("the invoice editor fields", () => {
  it("fills the fields from a stored address, every part a string", () => {
    expect(
      deliveryAddressFormValues({ ...ADDRESS, address_line2: null }),
    ).toEqual({ ...ADDRESS, address_line2: "", country: "SE" });
  });

  it("starts empty without an address, or with one that says nothing", () => {
    for (const raw of [null, undefined, { country: "DE" }]) {
      expect(deliveryAddressFormValues(raw)).toEqual(
        EMPTY_DELIVERY_ADDRESS_FORM,
      );
    }
    // A fresh copy each time: the form never writes into the shared constant.
    expect(deliveryAddressFormValues(null)).not.toBe(
      EMPTY_DELIVERY_ADDRESS_FORM,
    );
  });

  it("saves an untouched draft with the address it had", () => {
    const stored = normalizeDeliveryAddress(ADDRESS);
    expect(
      InvoiceDeliveryAddressSchema.parse(
        sent(deliveryAddressFormValues(stored)),
      ),
    ).toEqual(stored);
  });

  it('clears the address when the fields are emptied, and "Kundens land" stores no country', () => {
    expect(
      InvoiceDeliveryAddressSchema.parse(
        sent({ ...EMPTY_DELIVERY_ADDRESS_FORM }),
      ),
    ).toBeNull();
    expect(
      InvoiceDeliveryAddressSchema.parse(
        sent({ ...deliveryAddressFormValues(ADDRESS), country: "" }),
      ),
    ).toMatchObject({ city: "Exempelstad", country: null });
  });

  it("refuses a part longer than its field allows, the same limit the inputs carry", () => {
    const limit = DELIVERY_ADDRESS_MAX_LENGTH.postal_code;
    const accepts = (length: number) =>
      InvoiceDeliveryAddressSchema.safeParse(
        sent({
          ...deliveryAddressFormValues(ADDRESS),
          postal_code: "1".repeat(length),
        }),
      ).success;
    expect(accepts(limit + 1)).toBe(false);
    expect(accepts(limit)).toBe(true);
  });
});
