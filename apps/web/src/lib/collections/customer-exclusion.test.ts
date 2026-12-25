import { describe, expect, it } from "vitest";
import {
  customerExclusionOffered,
  customerExclusionPath,
} from "./customer-exclusion";

// "agrees with the route gate" runs where the gate does: services/api/src/api/tests/invoicing/test_collections_customer_exclusion.py.

describe("customerExclusionOffered", () => {
  it("shows the flag while collections is offered, connected or not", () => {
    expect(customerExclusionOffered("activate")).toBe(true);
    expect(customerExclusionOffered("ready")).toBe(true);
    expect(customerExclusionOffered("hidden")).toBe(false);
    expect(customerExclusionOffered("upgrade")).toBe(false);
    expect(customerExclusionOffered(null)).toBe(false);
    expect(customerExclusionOffered(undefined)).toBe(false);
  });
});

describe("customerExclusionPath", () => {
  it("is the session route", () => {
    expect(customerExclusionPath("abc")).toBe(
      "/customers/abc/collections-exclusion",
    );
  });
});
