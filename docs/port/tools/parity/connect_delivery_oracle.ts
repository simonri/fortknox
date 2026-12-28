/**
 * Oracle for the delivery family of packages/connect-contract (owner values in api/mcp/connect_delivery_contract.py,
 * invoicing.api.23) and lib/invoices/distribution's fake adapter. Recorded by record_invoicing_delivery.py.
 */

import {
  DELIVERY_OPERATIONS,
  DELIVERY_START_OPERATIONS,
  type DeliveryOperation,
} from "@accounted/connect-contract";
import { DELIVERY_FIXTURES } from "@/../packages/connect-contract/src/__tests__/fixtures";
import { createFakeDeliveryAdapter } from "@/lib/invoices/distribution/adapters/fake";

export const table = () => ({
  operations: Object.fromEntries(
    Object.entries(DELIVERY_OPERATIONS).map(
      ([name, { method, path, company }]) => [name, { method, path, company }],
    ),
  ),
  startOperations: DELIVERY_START_OPERATIONS,
});

export const fixtures = () => DELIVERY_FIXTURES;

export const parse = (
  operation: DeliveryOperation,
  side: "request" | "response",
  body: unknown,
) => {
  const r = DELIVERY_OPERATIONS[operation][side].safeParse(body);
  return r.success
    ? { success: true, data: r.data }
    : {
        success: false,
        issues: r.error.issues.map(({ code, path, message }) => ({
          code,
          path,
          message,
        })),
      };
};

/** `steps` ([minutes after the start, operation, input]) on one fake; a status input `{sent: n}` reads the nth receipt. */
export const walk = async (
  steps: [number, DeliveryOperation, Record<string, unknown>][],
) => {
  const start = Date.parse("2026-10-04T08:00:00.250Z");
  let now = start;
  const adapter = createFakeDeliveryAdapter({
    now: () => new Date(now),
    sent: new Map(),
  });
  const ctx = {
    companyId: "company-1",
    connectionHandle: "fake-connection-company-1",
  };
  const refs: string[] = [];
  const answers: unknown[] = [];
  for (const [minutes, operation, input] of steps) {
    now = start + minutes * 60_000;
    const body =
      typeof input.sent === "number"
        ? { deliveryRef: refs[input.sent % refs.length] ?? "nope" }
        : input;
    try {
      const answer = await adapter[operation](ctx, body as never);
      if (operation === "send")
        refs.push((answer as { deliveryRef: string }).deliveryRef);
      answers.push(answer);
    } catch (error) {
      const { code, message, detail } = error as Error & {
        code: string;
        detail: string | null;
      };
      answers.push({ refused: code, message, detail });
    }
  }
  return answers;
};
