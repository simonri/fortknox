/**
 * ledger.api.09's data exports for the Python port: the account role packs, the bas-data maps and the owner values
 * result-accounts.ts re-exports (RESULTATKONTO_FIRST/LAST, bookkeeping's value stubs). record_ledger_api09.py records
 * them beside the predicates it runs over account corpora.
 */
import {
  ACCOUNT_ROLES,
  PINNED_JURISDICTION,
} from "@/lib/bookkeeping/account-roles";
import { SE_BAS_ACCOUNT_ROLES } from "@/lib/bookkeeping/account-roles/se-bas";
import { ARTICLE_TYPE_SALES_ACCOUNTS } from "@/lib/bookkeeping/bas-data/article-type-sales-accounts";
import {
  SE_PURCHASE_CATEGORY_ACCOUNTS,
  SE_PURCHASE_CATEGORY_PACK,
} from "@/lib/bookkeeping/bas-data/purchase-category-accounts";
import {
  BUDGET_EXAMPLE_ACCOUNTS,
  RESULTATKONTO_FIRST,
  RESULTATKONTO_LAST,
} from "@/lib/bookkeeping/bas-data/result-accounts";

export function ownerValues(): Record<string, unknown> {
  return {
    ACCOUNT_ROLES,
    PINNED_JURISDICTION,
    SE_BAS_ACCOUNT_ROLES: Object.entries(SE_BAS_ACCOUNT_ROLES),
    ARTICLE_TYPE_SALES_ACCOUNTS: Object.entries(ARTICLE_TYPE_SALES_ACCOUNTS),
    SE_PURCHASE_CATEGORY_ACCOUNTS: Object.entries(
      SE_PURCHASE_CATEGORY_ACCOUNTS,
    ),
    SE_PURCHASE_CATEGORY_PACK_COUNTRY: SE_PURCHASE_CATEGORY_PACK.country,
    BUDGET_EXAMPLE_ACCOUNTS: Object.entries(BUDGET_EXAMPLE_ACCOUNTS),
    RESULTATKONTO_FIRST,
    RESULTATKONTO_LAST,
  };
}

/** SE_PURCHASE_CATEGORY_PACK.accountsFor, a method of an exported object. */
export function packAccountsFor(code: string): readonly string[] {
  return SE_PURCHASE_CATEGORY_PACK.accountsFor(code as never);
}

/** resolveAccountRole with the error's code, jurisdiction and role instead of a bare throw. */
export async function resolveRole(
  jurisdiction: string,
  role: string,
): Promise<unknown> {
  const { AccountRoleError, resolveAccountRole } = await import(
    "@/lib/bookkeeping/account-roles"
  );
  try {
    return { account: resolveAccountRole({ jurisdiction }, role as never) };
  } catch (error) {
    if (error instanceof AccountRoleError) {
      return {
        code: error.code,
        jurisdiction: error.jurisdiction,
        role: error.role,
        message: error.message,
      };
    }
    throw error;
  }
}
