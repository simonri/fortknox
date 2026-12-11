/**
 * The browser half of Accounted's src/lib/entitlements/keys.ts (tenancy, ported to Python as
 * api.companies.capabilities), copied for the command palette (web_shell.web.01): the capability keys and the
 * extension workspaces that require one. Keys are a stable contract shared with the API: add keys, never rename one.
 */
export const CAPABILITY = {
  ai: "ai",
  bank_sync: "bank_sync",
  skatteverket: "skatteverket",
  email_send: "email_send",
  org_lookup: "org_lookup",
  vat_validation: "vat_validation",
  currency_rates: "currency_rates",
  cloud_backup: "cloud_backup",
  migration: "migration",
  bolagsverket: "bolagsverket",
  stripe_payments: "stripe_payments",
  woocommerce_sync: "woocommerce_sync",
  shopify_sync: "shopify_sync",
  zettle_sync: "zettle_sync",
  multi_user: "multi_user",
  custom_sender_domain: "custom_sender_domain",
  peppol: "peppol",
  collections: "collections",
  signing: "signing",
} as const;

export type CapabilityKey = (typeof CAPABILITY)[keyof typeof CAPABILITY];

/**
 * Extension workspaces whose entire value is a paid service: hidden from the sidebar and the command palette, and
 * blocked at the page, for a company without the capability. invoice-inbox is not in it: the inbox, its own address
 * and the digital mailboxes (Kivra, Billo) that deliver into it are open on every plan; reading a document with AI is
 * gated on `ai` where it runs.
 */
export const EXTENSION_REQUIRED_CAPABILITY: Readonly<
  Partial<Record<string, CapabilityKey>>
> = {} as const;

/** Which paid capability (if any) an extension workspace requires to be usable. */
export function requiredCapabilityForExtension(
  sector: string,
  slug: string,
): CapabilityKey | undefined {
  return EXTENSION_REQUIRED_CAPABILITY[`${sector}/${slug}`];
}

/**
 * Extension workspaces the sandbox company sees locked although they need no capability, keyed by `sector/slug`:
 * their point is a connection to the outside (the inbox's own address, Kivra, Billo, Gmail) that an anonymous demo
 * visitor must not open.
 */
const SANDBOX_LOCKED_EXTENSIONS: ReadonlySet<string> = new Set([
  "general/invoice-inbox",
]);

/** Whether the sandbox company sees this extension's workspace locked: one that needs a capability, or one listed above. */
export function extensionLockedInSandbox(
  sector: string,
  slug: string,
): boolean {
  return (
    requiredCapabilityForExtension(sector, slug) !== undefined ||
    SANDBOX_LOCKED_EXTENSIONS.has(`${sector}/${slug}`)
  );
}
