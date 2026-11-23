import type { MouseEvent } from "react";
import { apiUrl } from "@/lib/api-base-url";
import { openApiFile } from "@/lib/bookkeeping/api-file";

/**
 * Props for the salary pages' links to API files (the payslip PDF, the bank list PDF, the Lönesammanställning).
 * Accounted linked straight to `/api/...` with `target="_blank"` and the session cookie rode along. Fortknox's API is
 * another origin behind a bearer token a link cannot carry, so the click fetches the file through openApiFile and
 * opens it in a new tab; the href stays the route's absolute URL for what the browser shows on hover. `path` is
 * Accounted's path without `/api`.
 */
export function apiFileLinkProps(path: string): {
  href: string;
  onClick: (event: MouseEvent<HTMLAnchorElement>) => void;
} {
  return {
    href: apiUrl(path),
    onClick: (event) => {
      event.preventDefault();
      void openApiFile(path, { newTab: true }).catch(() => undefined);
    },
  };
}
