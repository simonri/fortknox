import type { MouseEvent } from "react";
import { apiUrl } from "@/lib/api-base-url";
import { openApiFile } from "@/lib/bookkeeping/api-file";

/**
 * The anchor props of an archive file opened in a new tab, at its page when the path ends in `#page=N`. Accounted
 * linked straight to its same-origin `/api/documents/{id}/inline`; Fortknox's API is another origin behind a bearer
 * token, so the click fetches the file (openApiFile). `path` may carry Accounted's `/api`, as the search route's
 * source_href does.
 */
export function fileLinkProps(path: string) {
  const route = path.replace(/^\/api(?=\/)/, "");
  return {
    href: apiUrl(route),
    target: "_blank",
    rel: "noreferrer",
    onClick: (event: MouseEvent<Element>) => {
      event.preventDefault();
      event.stopPropagation();
      void openApiFile(route, { newTab: true });
    },
  };
}
