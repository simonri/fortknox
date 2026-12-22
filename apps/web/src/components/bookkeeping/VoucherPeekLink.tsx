import type { ComponentProps } from "react";
import { Link } from "@/components/auth/HrefLink";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/bookkeeping/VoucherPeekLink.tsx (bookkeeping.web.09): the plain link to the
 * verifikat's page the transactions list showed before the pin. The real one opens VoucherPeek beside the list on a
 * plain click; bookkeeping replaces this file with the port.
 */
export function VoucherPeekLink({
  entryId,
  ...props
}: Omit<ComponentProps<typeof Link>, "href"> & { entryId: string }) {
  markPortStub(
    "src/components/bookkeeping/VoucherPeekLink.tsx:VoucherPeekLink",
  );
  return <Link href={`/bookkeeping/${entryId}`} {...props} />;
}
