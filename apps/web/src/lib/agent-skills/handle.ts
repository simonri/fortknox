// What the share form reads of Accounted's src/lib/agent-skills/validation.ts; the API's rule is api.agent.skills.validation, which handle.test.ts pins this to.

/** A public author handle: lowercase letters, digits and hyphens, as shown after @ on the community page. */
export const AUTHOR_HANDLE = /^[a-z0-9][a-z0-9-]{0,38}$/;

/**
 * Handles nobody may publish under: they read as the product itself or as its
 * staff. A handle is only a display name (authors are not verified by it), so
 * these names must not be takeable at all.
 */
const RESERVED_HANDLES = new Set([
  "fortknox",
  "accounted",
  "gnubok",
  "admin",
  "administrator",
  "support",
  "help",
  "hjalp",
  "kundtjanst",
  "official",
  "staff",
  "team",
  "moderator",
  "granskare",
  "reviewer",
  "system",
  "root",
  "skatteverket",
  "bolagsverket",
  "anthropic",
  "claude",
  "openai",
  "chatgpt",
  "grok",
  "xai",
]);

/** Whether a handle is reserved: an exact name, or one that starts with the product's own names (fortknox-team). */
export function isReservedHandle(handle: string): boolean {
  const name = handle.toLowerCase();
  return (
    RESERVED_HANDLES.has(name) || /^(fortknox|accounted|gnubok)(-|$)/.test(name)
  );
}
