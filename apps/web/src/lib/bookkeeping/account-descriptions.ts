import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/account-descriptions.ts (ledger.api.01), which AccountNumber
 * (web_shell.web.02) reads; ledger replaces it with the port. AccountType is types/index.ts's union until the shared
 * web types land with the owner.
 */
export type AccountType =
  | "asset"
  | "equity"
  | "liability"
  | "revenue"
  | "expense"
  | "untaxed_reserves";

export interface AccountDescription {
  name: string;
  classLabel: string;
  type: AccountType;
  explanation: string;
}

export function getAccountDescription(
  _accountNumber: string,
): AccountDescription | undefined {
  throw new PortStub(
    "src/lib/bookkeeping/account-descriptions.ts:getAccountDescription",
  );
}
