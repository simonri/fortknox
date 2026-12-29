import type { ReactNode } from "react";

/**
 * Where Accounted says a feature needs a subscription. Fortknox is free (docs/port/RULINGS.md 17), so it says nothing;
 * the callers keep it so the note can return with a price.
 */
export function UpgradeNote(_props: {
  children?: ReactNode;
  className?: string;
  /** The link's text (PeppolReceiveSettings passes its own). */
  linkLabel?: string;
}) {
  return null;
}
