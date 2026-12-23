import type { AnchorHTMLAttributes } from "react";
import { Link } from "@/components/auth/HrefLink";
import { markPortStub } from "@/lib/port-stub";

/**
 * Behaving stub of Accounted's src/components/bookkeeping/VoucherPeekLink.tsx (bookkeeping.web.09), needed by
 * reconciliation.delta.01: the anchor to the verifikat page it is at head, without the side panel (VoucherPeek) a
 * plain click opens there. A plain click opens the page, as these links did at the previous pin.
 */
export function VoucherPeekLink({
  entryId,
  ...anchorProps
}: Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "href"> & {
  /** The verifikat (journal entry id) the link leads to. */
  entryId: string;
}) {
  markPortStub(
    "src/components/bookkeeping/VoucherPeekLink.tsx:VoucherPeekLink",
  );
  return <Link href={`/bookkeeping/${entryId}`} {...anchorProps} />;
}
