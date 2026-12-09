import { describe, expect, it } from "vitest";
import { bankCoveredByOpenPayments } from "@/lib/bank-feed/bank-coverage";
import { switchDeepLink, switchLinkFor } from "@/lib/bank-feed/switch-link";
import { peppolConnectionState } from "@/lib/invoices/peppol-access";
import { skvConnectionState } from "@/lib/notices/predicates";
import { paymentsConnectionRow } from "@/lib/payments/orders/connection-row";

// Fortknox-only cases for the state readers the Kopplingar rows use (ConnectionsSettingsContent at the f55bc8614
// pin); Accounted has no test of the section.

describe("skvConnectionState", () => {
  it("reads the ombud grant as connected, a missing session as off and a dead one as reconnect", () => {
    expect(skvConnectionState({ ombud: true })).toBe("connected");
    expect(skvConnectionState({ connected: false })).toBe("off");
    expect(skvConnectionState({ connected: true, needsReconsent: true })).toBe(
      "reconnect",
    );
    expect(
      skvConnectionState({ connected: true, expired: true, canRefresh: false }),
    ).toBe("reconnect");
    expect(
      skvConnectionState({ connected: true, expired: true, canRefresh: true }),
    ).toBe("connected");
  });
});

describe("peppolConnectionState", () => {
  it("reads a published identifier as receiving, send access alone as sending, else off", () => {
    expect(peppolConnectionState(null, "registered")).toBe("receiving");
    expect(peppolConnectionState({ send_enabled: false }, "pending")).toBe(
      "receiving",
    );
    expect(peppolConnectionState({ send_enabled: true }, null)).toBe(
      "sending",
    );
    expect(peppolConnectionState({ send_enabled: false }, "failed")).toBe(
      "off",
    );
  });
});

describe("paymentsConnectionRow", () => {
  it("shows the row when payments are open, points at Abonnemang when only a plan is missing, else hides it", () => {
    expect(paymentsConnectionRow({ available: true, reason: null })).toBe("on");
    expect(
      paymentsConnectionRow({ available: false, reason: "subscription" }),
    ).toBe("subscription");
    expect(
      paymentsConnectionRow(
        { available: false, reason: "subscription" },
        { selfHosted: true },
      ),
    ).toBe("hidden");
    expect(
      paymentsConnectionRow({ available: false, reason: "not_in_pilot" }),
    ).toBe("hidden");
    expect(paymentsConnectionRow(null)).toBe("hidden");
  });
});

describe("bank switch helpers", () => {
  it("counts every bank off the uncovered list as reached", () => {
    expect(bankCoveredByOpenPayments("SEB")).toBe(true);
    expect(bankCoveredByOpenPayments("Nordea First Card")).toBe(false);
    expect(bankCoveredByOpenPayments("Wise")).toBe(false);
    expect(bankCoveredByOpenPayments(null)).toBe(true);
  });

  it("links one waiting connection to its switch and several to Kopplingar", () => {
    expect(switchDeepLink("a b")).toBe(
      "/settings/connections?bank_connect_switch=a%20b",
    );
    expect(switchLinkFor({ pending: [{ connection_id: "x" }] })).toBe(
      "/settings/connections?bank_connect_switch=x",
    );
    expect(
      switchLinkFor({
        pending: [{ connection_id: "x" }, { connection_id: "y" }],
      }),
    ).toBe("/settings/connections");
  });
});
