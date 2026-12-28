/**
 * The browser-visible types of Accounted's src/lib/onboarding/first-thing.ts (onboarding.api.03's row), copied ahead for
 * HemFirstThing. pickFirstThing, which chooses the first thing on the server, comes with that row.
 */

/**
 * `import_bank_file` stands where `connect_bank` would when the deployment
 * offers no bank connection. `approve_proposals`: bookings somebody prepared
 * wait for the person's yes; they come before anything the person would
 * start themselves.
 */
export type FirstThingKind =
  | "approve_proposals"
  | "connect_bank"
  | "import_bank_file"
  | "book_bank_rows"
  | "find_receipts"
  | "go_through_documents";

/** What is in, for the lead line. */
export type FirstThingLead = "books_and_bank" | "bank" | "books" | "nothing";
