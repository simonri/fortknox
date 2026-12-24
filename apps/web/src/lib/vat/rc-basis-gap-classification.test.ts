// The rcGapClassification cases of src/lib/vat/__tests__/rc-basis-supplier-default.test.ts (the server's: services/api/src/api/tests/vat/test_rc_basis_supplier_default.py).
import { describe, expect, it } from "vitest";
import {
  coerceSupplyType,
  rcGapClassification,
} from "./rc-basis-gap-classification";

describe("rcGapClassification", () => {
  const shared = { supplierType: null, supplyType: "service" } as const;

  it("starts a row on its preselected supplier type, never on a silent EU default", () => {
    expect(rcGapClassification(undefined, "non_eu_business", shared)).toEqual({
      supplierType: "non_eu_business",
      supplyType: "service",
    });
    expect(rcGapClassification(undefined, "eu_business", shared)).toEqual({
      supplierType: "eu_business",
      supplyType: "service",
    });
    expect(rcGapClassification(undefined, null, shared)).toEqual({
      supplierType: null,
      supplyType: "service",
    });
  });

  it("lets the toolbar choice classify rows without a preselection, and the row choice win over both", () => {
    const toolbar = {
      supplierType: "swedish_business",
      supplyType: "goods",
    } as const;
    expect(rcGapClassification(undefined, null, toolbar)).toEqual(toolbar);
    expect(rcGapClassification(undefined, "eu_business", toolbar)).toEqual({
      supplierType: "eu_business",
      supplyType: "goods",
    });
    const own = { supplierType: "eu_business", supplyType: "service" } as const;
    expect(rcGapClassification(own, "non_eu_business", toolbar)).toEqual(own);
  });

  it("keeps taking the supplier type from elsewhere when the row only chose its supply type", () => {
    const goodsOnly = { supplierType: null, supplyType: "goods" } as const;
    expect(rcGapClassification(goodsOnly, null, shared)).toEqual({
      supplierType: null,
      supplyType: "goods",
    });
    expect(rcGapClassification(goodsOnly, "eu_business", shared)).toEqual({
      supplierType: "eu_business",
      supplyType: "goods",
    });
    expect(
      rcGapClassification(goodsOnly, null, {
        supplierType: "swedish_business",
        supplyType: "service",
      }),
    ).toEqual({
      supplierType: "swedish_business",
      supplyType: "goods",
    });
  });

  it("keeps goods off a supplier outside the EU: that is import VAT, not reverse charge", () => {
    expect(
      rcGapClassification(undefined, "non_eu_business", {
        supplierType: null,
        supplyType: "goods",
      }),
    ).toEqual({
      supplierType: "non_eu_business",
      supplyType: "service",
    });
    expect(coerceSupplyType("eu_business", "goods")).toBe("goods");
  });
});
